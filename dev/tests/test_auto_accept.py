"""Per-repo AI auto-accept policy, validation, and recovery loop tests (WI-d69febf5, D-332f350e).

Tests use isolated temp directories, fake HOME/LOOME_STATE_ROOT, and synthetic git repos only.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import autopilot  # noqa: E402
import config as cfg_mod  # noqa: E402
import self_apply  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow.run_store import RunStore  # noqa: E402

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.test",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.test",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class ConfigValidationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        env = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "CODEX_HOME": str(self.home / ".codex"),
            "LOOME_STATE_ROOT": str(self.sr),
            **GIT_ENV,
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("LOOME_PROJECT_CONFIG", None)

    def test_wi_d69febf5_defaults_and_bool_shorthand(self):
        self.assertFalse(cfg_mod.validate_auto_accept(None)["enabled"])
        self.assertFalse(cfg_mod.validate_auto_accept(False)["enabled"])
        enabled = cfg_mod.validate_auto_accept(True)
        self.assertTrue(enabled["enabled"])
        self.assertEqual(enabled["max_retries"], 3)
        self.assertEqual(enabled["rebase_retries"], 2)
        self.assertEqual(enabled["fetch_retries"], 3)
        self.assertEqual(enabled["continue_on"], ["check_failed", "review_must_fix", "rebase_conflict", "check_timeout"])
        self.assertEqual(enabled["rebase_on"], ["main_moved"])
        self.assertEqual(enabled["backoff_on"], ["fetch_failed", "review_quota", "review_malformed",
                                                 "review_empty", "review_unavailable", "review_timeout",
                                                 "review_failed"])

    def test_wi_d69febf5_object_override_and_errors(self):
        custom = cfg_mod.validate_auto_accept({
            "enabled": True,
            "max_retries": 5,
            "retry_backoff_seconds": 10,
            "max_backoff_seconds": 120,
            "backoff_on": ["fetch_failed", "network_error"],
        })
        self.assertEqual(custom["max_retries"], 5)
        self.assertEqual(custom["backoff_on"], ["fetch_failed", "network_error"])

        bad_values = [
            "yes",
            {"unknown": True},
            {"enabled": "true"},
            {"max_retries": -1},
            {"max_retries": True},
            {"fetch_retries": 1.5},
            {"continue_on": "check_failed"},
            {"continue_on": [""]},
            {"retry_backoff_seconds": 100, "max_backoff_seconds": 50},
        ]
        for bad in bad_values:
            with self.subTest(bad=bad), self.assertRaises(cfg_mod.ConfigError):
                cfg_mod.validate_auto_accept(bad)

    def test_wi_d69febf5_loome_project_json_enables_auto_accept(self):
        conf = cfg_mod.load(explicit=str(REPO / "dev" / "loome-project.json"), cwd=REPO)
        policy = conf.repo_auto_accept(REPO, name="loome")
        self.assertTrue(policy["enabled"])
        resolved = cfg_mod.resolve_repo_auto_accept(REPO)
        self.assertTrue(resolved["enabled"])

    def test_wi_d69febf5_project_json_validation_and_explicit_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "fake-loome"
            (root / "install").mkdir(parents=True)
            (root / "core").mkdir(parents=True)
            (root / "install" / "loome.py").write_text("# stub\n", encoding="utf-8")
            (root / "core" / "router.md").write_text("# router\n", encoding="utf-8")
            cfg_file = root / ".loome" / "config" / "project.json"
            cfg_file.parent.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)

            # Invalid auto_accept fails config.load
            cfg_file.write_text(json.dumps({
                "delivery": {
                    "project": "fake-loome",
                    "repositories": {"fake-loome": {"auto_accept": {"bad": 1}}},
                },
            }), encoding="utf-8")
            with self.assertRaises(cfg_mod.ConfigError):
                cfg_mod.load(explicit=str(cfg_file), cwd=root)

            # Explicit false overrides even for a loome-shaped checkout
            cfg_file.write_text(json.dumps({
                "delivery": {
                    "project": "fake-loome",
                    "repositories": {"fake-loome": {"auto_accept": False}},
                },
            }), encoding="utf-8")
            with mock.patch.dict(os.environ, {"LOOME_STATE_ROOT": str(Path(tmp) / "state")}):
                self.assertFalse(cfg_mod.resolve_repo_auto_accept(root)["enabled"])
                self.assertIsNone(self_apply.for_tick(str(root), "autopilot/x"))

    def test_wi_d69febf5_symlinked_dev_dir_is_rejected(self):
        root = self.tmp / "fake-loome-sym"
        root.mkdir()
        real_dev = self.tmp / "real-dev"
        real_dev.mkdir()
        (real_dev / "loome-project.json").write_text(json.dumps({
            "delivery": {
                "project": "fake-loome-sym",
                "repositories": {"fake-loome-sym": {"auto_accept": True}},
            },
        }), encoding="utf-8")
        (root / "dev").symlink_to(real_dev)
        self.assertFalse(cfg_mod.resolve_repo_auto_accept(root)["enabled"])

    def test_wi_a61cc431_resolve_repo_auto_accept_fails_closed_and_ignores_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "fake-loome"
            (root / "dev").mkdir(parents=True)
            (root / ".loome" / "config").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
            # dev/loome-project.json enables auto_accept, but .loome/config/project.json is malformed.
            (root / "dev" / "loome-project.json").write_text(json.dumps({
                "delivery": {
                    "project": "fake-loome",
                    "repositories": {"fake-loome": {"auto_accept": True}},
                },
            }), encoding="utf-8")
            (root / ".loome" / "config" / "project.json").write_text("{not-valid-json", encoding="utf-8")
            with mock.patch.dict(os.environ, {"LOOME_STATE_ROOT": str(Path(tmp) / "state")}):
                self.assertFalse(cfg_mod.resolve_repo_auto_accept(root)["enabled"])

            # Remove malformed config and verify LOOME_PROJECT_CONFIG does NOT override a specific repo.
            (root / ".loome" / "config" / "project.json").unlink()
            (root / "dev" / "loome-project.json").unlink()
            other_cfg = Path(tmp) / "other-project.json"
            other_cfg.write_text(json.dumps({
                "delivery": {
                    "project": "other",
                    "repositories": {"fake-loome": {"auto_accept": True}},
                },
            }), encoding="utf-8")
            with mock.patch.dict(os.environ, {
                "LOOME_STATE_ROOT": str(Path(tmp) / "state"),
                "LOOME_PROJECT_CONFIG": str(other_cfg),
            }):
                self.assertFalse(cfg_mod.resolve_repo_auto_accept(root)["enabled"])

    def test_wi_d69febf5_for_tick_gates_on_auto_accept_and_loome_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            biz = Path(tmp) / "biz-repo"
            biz.mkdir()
            with mock.patch.object(self_apply, "auto_accept_policy", lambda *_a, **_k: {"enabled": True}), \
                    mock.patch.object(self_apply, "apply", lambda *_a, **_k: {"ok": True, "sha": "abc"}):
                # Non-loome repo does not invoke loome self-reinstall path
                self.assertIsNone(self_apply.for_tick(str(biz), "autopilot/x"))
            with mock.patch.object(self_apply, "auto_accept_policy", lambda *_a, **_k: {"enabled": False}), \
                    mock.patch.object(self_apply, "is_loome_checkout", lambda _p: True), \
                    mock.patch.object(self_apply, "apply", lambda *_a, **_k: {"ok": True, "sha": "abc"}):
                self.assertIsNone(self_apply.for_tick(str(biz), "autopilot/x"))
            with mock.patch.object(self_apply, "auto_accept_policy", lambda *_a, **_k: {"enabled": True}), \
                    mock.patch.object(self_apply, "is_loome_checkout", lambda _p: True), \
                    mock.patch.object(self_apply, "apply", lambda *_a, **_k: {"ok": True, "sha": "abc"}):
                self.assertEqual(self_apply.for_tick(str(biz), "autopilot/x"), {"ok": True, "sha": "abc"})

    def test_wi_a61cc431_acceptance_for_tick_respects_repo_auto_accept(self):
        """WI-a61cc431: acceptance.for_tick honors explicit per-repo auto_accept, explicit item review_gate guards, and review_gate fallback."""
        import acceptance

        class _FakeDB:
            def __init__(self, records, *, linked=None, children=None):
                self._records = {r["id"]: r for r in records}
                self._linked = linked or {}
                self._children = children or {}

            def get(self, item_id):
                return self._records[item_id]

            def q(self, **kw):
                if "linked" in kw:
                    return list(self._linked.get(kw["linked"], []))
                if "parent" in kw:
                    return list(self._children.get(kw["parent"], []))
                return []

        rec = {
            "id": "wi-1",
            "alias": "WI-1",
            "kind": "work_item",
            "data": {"title": "Test item", "summary": "Summary", "acceptance": ["passes"]},
        }
        db = _FakeDB([rec])

        with tempfile.TemporaryDirectory() as tmp:
            biz = Path(tmp) / "biz-svc"
            biz.mkdir()
            # 1. Explicit auto_accept: true runs review_branch when item-level review_gate is unset.
            conf_true = cfg_mod.Config(None, {
                "delivery": {"repositories": {"biz-svc": {"auto_accept": True}}},
            }, biz)
            with mock.patch.object(acceptance, "review_branch", return_value={"ok": True, "review": "r.json"}) as m_rev:
                res = acceptance.for_tick(conf_true, db, "wi-1", str(biz), "autopilot/x", "main")
            self.assertEqual(res, {"ok": True, "review": "r.json"})
            self.assertEqual(m_rev.call_count, 1)

            # 1b. Repo auto_accept: true still respects explicit item-level review_gate: "required" (pre-review only).
            rec_req = {
                "id": "wi-req",
                "alias": "WI-REQ",
                "kind": "work_item",
                "data": {"title": "Sensitive", "summary": "Needs human", "review_gate": "required"},
            }
            db_req = _FakeDB([rec_req])
            with mock.patch.object(acceptance, "review_branch", return_value={"ok": True, "review": "req.json"}) as m_rev:
                res = acceptance.for_tick(conf_true, db_req, "wi-req", str(biz), "autopilot/x", "main")
            self.assertEqual(res, {"ok": True, "review": "req.json", "pre_review": True, "review_gate": "required"})
            self.assertEqual(m_rev.call_count, 1)

            # 1c. Repo auto_accept: true still respects parent & linked review_gate: "required" (pre-review only).
            parent_req = {
                "id": "wi-parent",
                "alias": "WI-PARENT",
                "kind": "work_item",
                "data": {"title": "Parent", "review_gate": "required"},
            }
            child_unset = {
                "id": "wi-child",
                "alias": "WI-CHILD",
                "kind": "work_item",
                "data": {"title": "Child", "parent": "wi-parent"},
            }
            db_parent = _FakeDB([parent_req, child_unset])
            with mock.patch.object(acceptance, "review_branch", return_value={"ok": True, "review": "p.json"}) as m_rev:
                res = acceptance.for_tick(conf_true, db_parent, "wi-child", str(biz), "autopilot/x", "main")
            self.assertEqual(res, {"ok": True, "review": "p.json", "pre_review": True, "review_gate": "required"})
            self.assertEqual(m_rev.call_count, 1)

            linked_req = {
                "id": "wi-linked-req",
                "alias": "WI-LINKED",
                "kind": "work_item",
                "data": {"title": "Linked", "review_gate": "required"},
            }
            db_linked = _FakeDB([rec, linked_req], linked={"wi-1": [linked_req]})
            with mock.patch.object(acceptance, "review_branch", return_value={"ok": True, "review": "l.json"}) as m_rev:
                res = acceptance.for_tick(conf_true, db_linked, "wi-1", str(biz), "autopilot/x", "main")
            self.assertEqual(res, {"ok": True, "review": "l.json", "pre_review": True, "review_gate": "required"})
            self.assertEqual(m_rev.call_count, 1)

            # 1d. Repo auto_accept: true runs AI acceptance when item-level review_gate is explicitly "auto".
            rec_auto = {
                "id": "wi-auto",
                "alias": "WI-AUTO",
                "kind": "work_item",
                "data": {"title": "Auto item", "parent": "wi-parent", "review_gate": "auto"},
            }
            db_auto = _FakeDB([parent_req, rec_auto])
            with mock.patch.object(acceptance, "review_branch", return_value={"ok": True, "review": "r2.json"}) as m_rev:
                res = acceptance.for_tick(conf_true, db_auto, "wi-auto", str(biz), "autopilot/x", "main")
            self.assertEqual(res, {"ok": True, "review": "r2.json"})
            self.assertEqual(m_rev.call_count, 1)

            # 2. Explicit auto_accept: false returns None even when review_gate is auto.
            conf_false = cfg_mod.Config(None, {
                "delivery": {
                    "policies": {"review_gate": {"default": "auto"}},
                    "repositories": {"biz-svc": {"auto_accept": False}},
                },
            }, biz)
            with mock.patch.object(acceptance, "review_branch", return_value={"ok": True}) as m_rev:
                res = acceptance.for_tick(conf_false, db, "wi-1", str(biz), "autopilot/x", "main")
            self.assertIsNone(res)
            self.assertEqual(m_rev.call_count, 0)

            # 3. Unset auto_accept falls back to delivery.policies.review_gate.
            conf_fallback_auto = cfg_mod.Config(None, {
                "delivery": {"policies": {"review_gate": {"default": "auto"}}},
            }, biz)
            with mock.patch.object(acceptance, "review_branch", return_value={"ok": True}) as m_rev:
                res = acceptance.for_tick(conf_fallback_auto, db, "wi-1", str(biz), "autopilot/x", "main")
            self.assertEqual(res, {"ok": True})
            self.assertEqual(m_rev.call_count, 1)

            conf_fallback_req = cfg_mod.Config(None, {
                "delivery": {"policies": {"review_gate": {"default": "required"}}},
            }, biz)
            with mock.patch.object(acceptance, "review_branch", return_value={"ok": True, "review": "fb.json"}) as m_rev:
                res = acceptance.for_tick(conf_fallback_req, db, "wi-1", str(biz), "autopilot/x", "main")
            self.assertEqual(res, {"ok": True, "review": "fb.json", "pre_review": True, "review_gate": "required"})
            self.assertEqual(m_rev.call_count, 1)

    def test_wi_a61cc431_accept_hook_forwards_logical_repo_name_and_supports_legacy_hooks(self):
        """WI-a61cc431: autopilot._accept and delivery.autopilot_hooks.accept forward logical repo `name`."""
        import acceptance
        import delivery
        from types import SimpleNamespace

        row = {"run_id": "r-alias", "start_args": {"autopilot": {"item": {"id": "wi-alias"}}}}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Directory basename differs from logical registry name "logical-svc".
            actual_dir = root / "different-dir-name"
            actual_dir.mkdir()
            entry = {"name": "logical-svc", "repo": str(actual_dir), "branch": "autopilot/x", "base": "main"}

            # 1. Legacy 4-arg hook continues to work without TypeError.
            legacy_calls = []
            res_legacy = autopilot._accept(
                lambda item_id, repo, branch, base: legacy_calls.append((item_id, repo, branch, base)) or {"ok": True},
                row,
                entry,
            )
            self.assertEqual(res_legacy, {"ok": True})
            self.assertEqual(legacy_calls, [("wi-alias", str(actual_dir), "autopilot/x", "main")])

            # 2. Keyword-capable hook receives logical repo `name`.
            named_calls = []

            def named_hook(item_id, repo, branch, base, *, name=None):
                named_calls.append((item_id, repo, branch, base, name))
                return {"ok": True, "review": "ok.json"}

            res_named = autopilot._accept(named_hook, row, entry)
            self.assertEqual(res_named, {"ok": True, "review": "ok.json"})
            self.assertEqual(named_calls, [("wi-alias", str(actual_dir), "autopilot/x", "main", "logical-svc")])

            # 3. End-to-end delivery.autopilot_hooks(... )["accept"] forwards `name` into acceptance.for_tick.
            proj = root / "proj"
            (proj / ".loome" / "config").mkdir(parents=True)
            cfg_path = proj / ".loome" / "config" / "project.json"
            cfg_path.write_text(json.dumps({
                "delivery": {
                    "project": "demo",
                    "policies": {"review_gate": {"default": "auto"}},
                    "repositories": {
                        "logical-svc": {"auto_accept": False},
                        "logical-auto": {"auto_accept": True},
                    },
                },
            }), encoding="utf-8")

            class _StubDB:
                def __init__(self, *_a, **_k):
                    pass

                def get(self, item_id):
                    return {"id": item_id, "alias": "WI-ALIAS", "kind": "work_item", "data": {"title": "Alias test"}}

                def q(self, **_k):
                    return []

            hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(cfg_path), db=None))
            with mock.patch.object(delivery.data_mod, "Data", _StubDB), \
                    mock.patch.object(acceptance, "review_branch", return_value={"ok": True, "review": "r.json"}) as m_rev:
                # Explicit auto_accept: false on logical-svc overrides review_gate: auto -> returns None.
                self.assertIsNone(autopilot._accept(hooks["accept"], row, entry))
                self.assertEqual(m_rev.call_count, 0)

                # Explicit auto_accept: true on logical-auto runs AI acceptance despite directory basename mismatch.
                entry_auto = {**entry, "name": "logical-auto"}
                self.assertEqual(
                    autopilot._accept(hooks["accept"], row, entry_auto),
                    {"ok": True, "review": "r.json"},
                )
                self.assertEqual(m_rev.call_count, 1)


class RecoveryDecisionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        home = root / "home"
        home.mkdir()
        sr = root / "state"
        sr.mkdir()
        env = mock.patch.dict(os.environ, {
            "HOME": str(home),
            "CODEX_HOME": str(home / ".codex"),
            "LOOME_STATE_ROOT": str(sr),
        })
        env.start()
        self.addCleanup(env.stop)
        self.now = dt.datetime(2026, 12, 24, 2, 0, 0, tzinfo=dt.timezone.utc)
        self.policy = cfg_mod.validate_auto_accept({
            "enabled": True,
            "max_retries": 2,
            "rebase_retries": 2,
            "fetch_retries": 3,
            "retry_backoff_seconds": 60,
            "max_backoff_seconds": 180,
        })

    def test_wi_d69febf5_continue_rebase_backoff_and_caps(self):
        state: dict = {}
        action, info = autopilot._auto_accept_recovery(
            self.policy, state, {"ok": False, "code": "check_failed"}, None, self.now,
        )
        self.assertEqual((action, info["attempt"], info["limit"]), ("continue_run", 1, 2))
        action, info = autopilot._auto_accept_recovery(
            self.policy, state, {"ok": False, "code": "review_must_fix"}, None, self.now,
        )
        self.assertEqual((action, info["attempt"], info["limit"]), ("continue_run", 2, 2))
        action, info = autopilot._auto_accept_recovery(
            self.policy, state, {"ok": False, "code": "check_failed"}, None, self.now,
        )
        self.assertEqual((action, info["reason"]), ("hitl", "max_retries_exhausted"))

        r_state: dict = {}
        for expected in (1, 2):
            action, info = autopilot._auto_accept_recovery(
                self.policy, r_state, {"ok": False, "code": "main_moved"}, None, self.now,
            )
            self.assertEqual((action, info["attempt"]), ("retry_rebase", expected))
        action, info = autopilot._auto_accept_recovery(
            self.policy, r_state, {"ok": False, "code": "main_moved"}, None, self.now,
        )
        self.assertEqual((action, info["reason"]), ("hitl", "rebase_retries_exhausted"))

        f_state: dict = {}
        delays = []
        for _ in range(3):
            action, info = autopilot._auto_accept_recovery(
                self.policy, f_state, {"ok": False, "code": "fetch_failed"}, None, self.now,
            )
            self.assertEqual(action, "retry_backoff")
            delays.append(info["delay_seconds"])
        self.assertEqual(delays, [60, 120, 180])
        action, info = autopilot._auto_accept_recovery(
            self.policy, f_state, {"ok": False, "code": "fetch_failed"}, None, self.now,
        )
        # D-a7075474 / D-9b711ba7: env transients route to env_wait/ops_recovery instead of human H4.
        self.assertEqual((action, info["reason"]), ("env_wait", "env_blocked:fetch_failed"))

    def test_wi_d69febf5_hard_gates_escalate_immediately(self):
        cases = [
            ({"ok": False, "code": "sync_failed", "sha": "a" * 40}, None, "post_merge_sha"),
            ({"ok": False, "code": "safety_path_requires_human"}, None, "hard_gate:safety_path_requires_human"),
            ({"ok": False, "code": "main_not_checked_out"}, None, "non_retryable:main_not_checked_out"),
            ({"ok": False, "code": "worktree_failed"}, None, "non_recoverable:worktree_failed"),
            ({"ok": False, "code": "check_failed"}, {"outcome": "needs_decision", "needs": [{"question": "Q"}]},
             "outcome_asks:needs_decision"),
            ({"ok": False, "code": "check_failed"}, {"outcome": "blocked", "summary": "blocked"},
             "outcome_asks:blocked"),
        ]
        for failure, outcome, expected_reason in cases:
            with self.subTest(expected_reason=expected_reason):
                action, info = autopilot._auto_accept_recovery(
                    self.policy, {}, failure, outcome, self.now,
                )
                self.assertEqual(action, "hitl")
                self.assertEqual(info["reason"], expected_reason)
        # D-a7075474 / WI-cd882558: main_dirty and main_not_synced are decoupled as env transients.
        for code in ("main_dirty", "main_not_synced"):
            with self.subTest(env_transient=code):
                action, info = autopilot._auto_accept_recovery(
                    self.policy, {}, {"ok": False, "code": code}, None, self.now,
                )
                self.assertEqual(action, "retry_backoff")
                self.assertTrue(info.get("env_transient"))

    def test_wi_d69febf5_zero_limit_policy_boundaries(self):
        zero_policy = cfg_mod.validate_auto_accept({
            "enabled": True,
            "max_retries": 0,
            "rebase_retries": 0,
            "fetch_retries": 0,
        })
        for code, expected in (
            ("check_failed", ("hitl", "max_retries_exhausted")),
            ("main_moved", ("hitl", "rebase_retries_exhausted")),
            ("fetch_failed", ("env_wait", "env_blocked:fetch_failed")),
            ("main_dirty", ("env_wait", "env_blocked:main_dirty")),
            ("main_not_synced", ("env_wait", "env_blocked:main_not_synced")),
        ):
            with self.subTest(code=code):
                action, info = autopilot._auto_accept_recovery(
                    zero_policy, {}, {"ok": False, "code": code}, None, self.now,
                )
                self.assertEqual((action, info["reason"]), expected)


class FinishedLoopTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        env = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "CODEX_HOME": str(self.home / ".codex"),
            "LOOME_STATE_ROOT": str(self.sr),
            **GIT_ENV,
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("LOOME_PROJECT_CONFIG", None)
        self.store = RunStore(autopilot.default_db_path(self.sr))
        self.now = dt.datetime(2026, 12, 24, 2, 0, 0, tzinfo=dt.timezone.utc)
        self.repo, self.clone, self.base = self._make_repo()
        self.policy = cfg_mod.validate_auto_accept({
            "enabled": True,
            "max_retries": 2,
            "rebase_retries": 1,
            "fetch_retries": 1,
            "retry_backoff_seconds": 60,
            "max_backoff_seconds": 300,
        })

    def _make_repo(self) -> tuple[Path, Path, str]:
        repo = self.tmp / "repo"
        repo.mkdir()
        (repo / "README.md").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "init")
        base = _git(repo, "rev-parse", "main")
        wt_root = autopilot.ap_dir(self.sr) / "worktrees"
        wt_root.mkdir(parents=True, exist_ok=True)
        clone = wt_root / "r1"
        subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
        _git(clone, "remote", "remove", "origin")
        _git(clone, "checkout", "-q", "-b", "autopilot/x")
        (clone / "feature.py").write_text("x = 1\n", encoding="utf-8")
        _git(clone, "add", ".")
        _git(clone, "commit", "-q", "-m", "feat")
        return repo, clone, base

    def _make_row(self, run_id: str = "r1") -> dict:
        prompt = self.tmp / "orig-prompt.txt"
        prompt.write_text("Implement WI-d69febf5\n", encoding="utf-8")
        sa = {
            "cwd": str(self.clone),
            "prompt_file": str(prompt),
            "autopilot": {
                "item": {"id": "wi-1"},
                "repo": str(self.repo),
                "branch": "autopilot/x",
                "base": self.base,
            },
        }
        self.store.create_run(
            run_id=run_id,
            kind="background",
            status="ready",
            worktree=str(self.clone),
            branch="autopilot/x",
            session_id="sess-1",
            work_item_ref="WI-d69febf5",
            start_args=sa,
        )
        return self.store.get_run(run_id)

    def _run_finished(self, self_apply_fn, now=None) -> dict:
        out = {
            "applied": [], "accepted": [], "manual": [], "cleaned": [],
            "items_opened": [], "denials": [], "warnings": [],
        }
        items = autopilot._Items(self.sr, None, now or self.now, None)
        with mock.patch.object(autopilot, "_auto_accept_policy", lambda _target: dict(self.policy)):
            autopilot._finished(
                self.sr, self.store, items, out,
                self_apply=self_apply_fn, now=now or self.now,
            )
        return out

    def _open_h4(self) -> list[dict]:
        return [i for i in hitl.list_items(self.sr, status="open") if i.get("gate") == "H4"]

    def test_wi_d69febf5_check_failed_and_review_must_fix_auto_continue_without_h4(self):
        self._make_row("r1")
        out = self._run_finished(lambda _r, _b: {
            "ok": False, "code": "review_must_fix", "detail": "1 must-fix: missing test",
            "review": "autopilot/reviews/r1.json",
        })
        row = self.store.get_run("r1")
        self.assertEqual(row["status"], "queued")
        self.assertEqual(self._open_h4(), [])
        self.assertEqual(out["auto_accept_retries"][0]["action"], "continue_run")
        self.assertEqual(out["auto_accept_retries"][0]["code"], "review_must_fix")
        self.assertTrue(self.clone.is_dir())
        resume_file = Path(row["start_args"]["autopilot"]["resume"]["prompt_file"])
        content = resume_file.read_text(encoding="utf-8")
        self.assertIn("review_must_fix", content)
        self.assertIn("autopilot/reviews/r1.json", content)

    def test_wi_d69febf5_main_moved_retries_without_h4_then_applies(self):
        self._make_row("r1")
        out1 = self._run_finished(lambda _r, _b: {"ok": False, "code": "main_moved", "detail": "moved"})
        self.assertEqual(self._open_h4(), [])
        self.assertEqual(out1["auto_accept_retries"][0]["action"], "retry_rebase")
        self.assertEqual(self.store.get_run("r1")["status"], "ready")

        out2 = self._run_finished(lambda _r, _b: {"ok": True, "sha": "b" * 40})
        self.assertEqual(self._open_h4(), [])
        self.assertEqual(out2["applied"], [{"run_id": "r1", "sha": "b" * 40}])

    def test_wi_d69febf5_fetch_failed_backs_off_then_escalates_on_exhaustion(self):
        self._make_row("r1")
        out1 = self._run_finished(lambda _r, _b: {"ok": False, "code": "fetch_failed", "detail": "timeout"})
        self.assertEqual(self._open_h4(), [])
        self.assertEqual(out1["auto_accept_retries"][0]["action"], "retry_backoff")
        self.assertEqual(out1["auto_accept_retries"][0]["delay_seconds"], 60)

        # Within backoff window: does not call self_apply again, does not open H4
        called = []
        out2 = self._run_finished(
            lambda _r, _b: called.append(True) or {"ok": False, "code": "fetch_failed", "detail": "timeout"},
            now=self.now + dt.timedelta(seconds=30),
        )
        self.assertEqual(called, [])
        self.assertEqual(self._open_h4(), [])
        self.assertEqual(len(out2["auto_accept_waiting"]), 1)

        # After backoff expires: retries and hits limit -> routes to ops_recovery env_wait (no human H4)
        out3 = self._run_finished(
            lambda _r, _b: {"ok": False, "code": "fetch_failed", "detail": "still down"},
            now=self.now + dt.timedelta(seconds=61),
        )
        self.assertEqual(self._open_h4(), [])
        self.assertEqual(len(out3["env_blocked"]), 1)
        self.assertEqual(out3["env_blocked"][0]["code"], "fetch_failed")
        row = self.store.get_run("r1")
        aa = row["start_args"]["autopilot"]["auto_accept"]
        self.assertEqual(aa["escalated_reason"], "env_blocked:fetch_failed")
        self.assertEqual(aa["env_block_code"], "fetch_failed")
        self.assertTrue(str(aa.get("escalated_generation") or "").startswith("sha256:"))
        ops_items = hitl.list_ops_recovery(self.sr, status="open")
        self.assertTrue(any(i.get("code") == "fetch_failed" and i.get("action") == "env_wait" for i in ops_items))

    def test_wi_d69febf5_hard_gate_escalates_immediately_to_h4(self):
        self._make_row("r1")
        out = self._run_finished(lambda _r, _b: {
            "ok": False, "code": "safety_path_requires_human", "detail": "touches hook",
        })
        h4 = self._open_h4()
        self.assertEqual(len(h4), 1)
        self.assertNotIn("auto_accept_retries", out)
        self.assertIn("hard_gate:safety_path_requires_human", h4[0]["body"])

    def test_wi_d69febf5_continue_run_blocked_by_gate_raised_preserves_attempt_and_reason(self):
        self._make_row("r1")
        sa = dict(self.store.get_run("r1")["start_args"])
        sa["denials"] = [{"tool": "Bash", "class": "GATE", "kind": "network", "source": "hook"}]
        self.store.set_fields("r1", start_args=sa)
        out = self._run_finished(lambda _r, _b: {
            "ok": False, "code": "check_failed", "detail": "test failed",
        })
        self.assertEqual(self.store.get_run("r1")["status"], "ready")
        h4 = self._open_h4()
        self.assertEqual(len(h4), 1)
        self.assertNotIn("auto_accept_retries", out)
        aa = self.store.get_run("r1")["start_args"]["autopilot"]["auto_accept"]
        self.assertEqual(aa["escalated_reason"], "gate_raised")
        self.assertEqual(int(aa.get("continue_attempts") or 0), 0)
        self.assertIn("gate_raised", h4[0]["body"])

    def test_wi_d69febf5_non_session_restart_valid_and_missing_prompt_file(self):
        self._make_row("r_valid")
        self.store.set_fields("r_valid", session_id=None)
        out1 = self._run_finished(lambda _r, _b: {
            "ok": False, "code": "check_failed", "detail": "AssertionError in test_x",
        })
        row1 = self.store.get_run("r_valid")
        self.assertEqual(row1["status"], "queued")
        self.assertEqual(row1["start_args"]["autopilot"]["resume"]["reason"], "restart")
        self.assertEqual(out1["auto_accept_retries"][0]["action"], "continue_run")
        prompt_text = Path(row1["start_args"]["autopilot"]["resume"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("Implement WI-d69febf5", prompt_text)
        self.assertIn("AssertionError in test_x", prompt_text)
        self.assertIn("do not push, merge, deploy, or send anything outside this worktree", prompt_text)

        # Missing prompt_file escalates to H4 with concrete escalated_reason
        self._make_row("r_missing")
        sa = dict(self.store.get_run("r_missing")["start_args"])
        sa["prompt_file"] = str(self.tmp / "does-not-exist.txt")
        self.store.set_fields("r_missing", session_id=None, start_args=sa)
        out2 = self._run_finished(lambda _r, _b: {
            "ok": False, "code": "check_failed", "detail": "AssertionError",
        })
        h4 = self._open_h4()
        self.assertEqual(len(h4), 1)
        self.assertNotIn("auto_accept_retries", out2)
        aa = self.store.get_run("r_missing")["start_args"]["autopilot"]["auto_accept"]
        self.assertEqual(aa["escalated_reason"], "missing_prompt_file")
        self.assertIn("missing_prompt_file", h4[0]["body"])

    def test_wi_d69febf5_non_session_restart_bad_cwd_escalates(self):
        # Missing or mismatched cwd escalates to H4 with concrete escalated_reason
        self._make_row("r_bad_cwd")
        sa_cwd = dict(self.store.get_run("r_bad_cwd")["start_args"])
        sa_cwd.pop("cwd", None)
        self.store.set_fields("r_bad_cwd", session_id=None, start_args=sa_cwd)
        out3 = self._run_finished(lambda _r, _b: {
            "ok": False, "code": "check_failed", "detail": "AssertionError",
        })
        self.assertNotIn("auto_accept_retries", out3)
        aa_cwd = self.store.get_run("r_bad_cwd")["start_args"]["autopilot"]["auto_accept"]
        self.assertEqual(aa_cwd["escalated_reason"], "cwd_mismatch")

    def test_wi_d69febf5_non_session_restart_launch_row_two_consecutive_restarts(self):
        self._make_row("r_launch")
        self.store.set_fields("r_launch", session_id=None)
        out_ctx = {
            "started": [], "manual": [], "warnings": [], "skipped": [],
            "applied": [], "accepted": [], "cleaned": [], "items_opened": [], "denials": [],
        }
        items = autopilot._Items(self.sr, None, self.now, None)
        launched_prompts: list[str] = []

        def _fake_launcher(args, _name):
            if "--prompt-file" in args:
                launched_prompts.append(args[args.index("--prompt-file") + 1])
            return None

        ctx = autopilot._Ctx(
            self.sr, self.store, {}, items, None, _fake_launcher,
            None, None, None, None, self.now, out_ctx,
        )

        # Round 1: _finished -> _launch_row
        self._run_finished(lambda _r, _b: {
            "ok": False, "code": "check_failed", "detail": "First failure detail",
        })
        row1 = self.store.get_run("r_launch")
        self.assertEqual(row1["status"], "queued")
        self.assertEqual(autopilot._launch_row(ctx, row1), "started")
        launched1 = self.store.get_run("r_launch")
        ap1 = launched1["start_args"]["autopilot"]
        self.assertNotIn("restart_attempt", ap1)
        self.assertEqual(ap1["orig_prompt_file"], str(self.tmp / "orig-prompt.txt"))

        # Simulate runner finishing round 1 and hitting a 2nd failure -> _finished -> _launch_row
        self.store.transition("r_launch", ["running"], "ready", pid=None, pid_started_at=None, boot_time=None)
        self._run_finished(lambda _r, _b: {
            "ok": False, "code": "check_failed", "detail": "Second failure detail",
        })
        row2 = self.store.get_run("r_launch")
        self.assertEqual(row2["status"], "queued")
        self.assertEqual(autopilot._launch_row(ctx, row2), "started")
        launched2 = self.store.get_run("r_launch")
        ap2 = launched2["start_args"]["autopilot"]
        self.assertNotIn("restart_attempt", ap2)
        self.assertEqual(ap2["orig_prompt_file"], str(self.tmp / "orig-prompt.txt"))

        # 2nd restart prompt uses original prompt, NOT nested 1st restart prompt
        p2_text = Path(launched2["start_args"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("Implement WI-d69febf5", p2_text)
        self.assertIn("Second failure detail", p2_text)
        self.assertNotIn("First failure detail", p2_text)
        self.assertEqual(p2_text.count(autopilot.RESUME_PREAMBLE), 1)

    def test_wi_d69febf5_left_and_auto_accept_continue_budgets_independent(self):
        # Part A: prior reason='left' attempts do not consume auto_accept.max_retries (2)
        self._make_row("r_indep_a")
        sa = dict(self.store.get_run("r_indep_a")["start_args"])
        sa["autopilot"]["auto_continue_attempts"] = 2
        self.store.set_fields("r_indep_a", start_args=sa)
        for expected_attempt in (1, 2):
            out = self._run_finished(lambda _r, _b, i=expected_attempt: {
                "ok": False, "code": "check_failed", "detail": f"fail {i}",
            })
            self.assertEqual(out["auto_accept_retries"][0]["attempt"], expected_attempt)
            row = self.store.get_run("r_indep_a")
            self.assertEqual(row["status"], "queued")
            self.assertEqual(row["start_args"]["autopilot"]["auto_continue_attempts"], 2)
            self.assertEqual(row["start_args"]["autopilot"]["auto_accept"]["continue_attempts"], expected_attempt)
            self.store.transition("r_indep_a", ["queued"], "ready")

        # 3rd failure exhausts auto_accept.max_retries=2 and escalates
        self._run_finished(lambda _r, _b: {"ok": False, "code": "check_failed", "detail": "fail 3"})
        self.assertEqual(len(self._open_h4()), 1)

    def test_wi_d69febf5_auto_accept_attempts_do_not_exhaust_left_budget(self):
        # Prior auto_accept continue_attempts do not trigger ac_stopped_now on reason='left'
        self._make_row("r_indep_b")
        sa_b = dict(self.store.get_run("r_indep_b")["start_args"])
        sa_b["autopilot"]["auto_accept"] = {"continue_attempts": 3}
        self.store.set_fields("r_indep_b", start_args=sa_b)
        out_b = {
            "applied": [], "accepted": [], "manual": [], "cleaned": [],
            "items_opened": [], "denials": [], "warnings": [],
        }
        items = autopilot._Items(self.sr, None, self.now, None)
        with mock.patch.object(autopilot, "_outcome", return_value={
            "outcome": "done", "needs": [], "left": ["finish docs"], "error": None,
        }), \
                mock.patch.object(autopilot, "_auto_continue_settings", return_value=(True, 2)):
            autopilot._finished(
                self.sr, self.store, items, out_b,
                self_apply=lambda _r, _b: {"ok": True, "sha": "c" * 40},
                now=self.now,
            )
        row_b = self.store.get_run("r_indep_b")
        self.assertEqual(row_b["status"], "queued")
        self.assertEqual(out_b["auto_continued"][0]["reason"], "left")
        self.assertEqual(row_b["start_args"]["autopilot"]["auto_continue_attempts"], 1)

    def test_wi_a61cc431_non_loome_disabled_auto_accept_does_not_enter_auto_accept_recovery(self):
        """Non-loome repos with `auto_accept: false` bypass `_auto_accept_recovery` for `review_must_fix`.

        Per-repo `auto_accept: true` on non-loome repos now routes through `_auto_accept_recovery`
        (verified separately by `test_wi_a61cc431_non_loome_auto_accept_review_must_fix_uses_auto_accept_recovery`),
        while disabled `auto_accept` continues to escalate `review_must_fix` directly to H4.
        """
        self._make_row("r_non_loome")
        out = {
            "applied": [], "accepted": [], "manual": [], "cleaned": [],
            "items_opened": [], "denials": [], "warnings": [],
        }
        items = autopilot._Items(self.sr, None, self.now, None)
        disabled_policy = {**self.policy, "enabled": False}
        with mock.patch.object(autopilot, "_auto_accept_policy", lambda _target: dict(disabled_policy)), \
                mock.patch.object(autopilot, "_auto_continue_settings", return_value=(False, 0)):
            autopilot._finished(
                self.sr, self.store, items, out,
                self_apply=lambda _r, _b: None,
                accept=lambda *_a: {"ok": False, "code": "review_must_fix", "detail": "missing doc", "review": "r.json"},
                now=self.now,
            )
        self.assertNotIn("auto_accept_retries", out)
        row = self.store.get_run("r_non_loome")
        self.assertIsNone(row["start_args"]["autopilot"].get("auto_accept"))
        h4 = self._open_h4()
        self.assertEqual(len(h4), 1)
        self.assertNotIn("Auto-accept escalated", h4[0]["body"])

    def test_wi_d69febf5_send_and_retry_clear_stale_auto_accept_state(self):
        # 1. `run send` on ready + `_messages` clears ap["auto_accept"]
        self._make_row("r_send")
        sa = dict(self.store.get_run("r_send")["start_args"])
        sa["autopilot"]["auto_accept"] = {
            "fetch_attempts": 1,
            "escalated_reason": "fetch_retries_exhausted",
        }
        self.store.set_fields("r_send", start_args=sa)
        autopilot.send(self.sr, "r_send", "please check again")
        out = {"messages": [], "held_messages": [], "warnings": []}
        autopilot._messages(self.sr, self.store, out)
        row_send = self.store.get_run("r_send")
        self.assertEqual(row_send["status"], "queued")
        self.assertNotIn("auto_accept", row_send["start_args"]["autopilot"])

        # 2. `run retry` on manual clears ap["auto_accept"]
        self._make_row("r_retry")
        sa_r = dict(self.store.get_run("r_retry")["start_args"])
        sa_r["autopilot"]["auto_accept"] = {
            "continue_attempts": 2,
            "escalated_reason": "max_retries_exhausted",
        }
        self.store.set_fields("r_retry", status="manual", start_args=sa_r)
        autopilot.retry(self.sr, "r_retry")
        row_retry = self.store.get_run("r_retry")
        self.assertEqual(row_retry["status"], "queued")
        self.assertNotIn("auto_accept", row_retry["start_args"]["autopilot"])

        # 3. Fresh settlement pops stale escalated_reason when auto_accept succeeds
        self._make_row("r_fresh")
        sa_f = dict(self.store.get_run("r_fresh")["start_args"])
        sa_f["autopilot"]["auto_accept"] = {"escalated_reason": "stale_reason"}
        self.store.set_fields("r_fresh", start_args=sa_f)
        self._run_finished(lambda _r, _b: {"ok": True, "sha": "d" * 40})
        aa_f = self.store.get_run("r_fresh")["start_args"]["autopilot"].get("auto_accept") or {}
        self.assertNotIn("escalated_reason", aa_f)

    def test_wi_d69febf5_disallowed_custody_blocks_continue_run(self):
        self._make_row("r_custody")
        sa = dict(self.store.get_run("r_custody")["start_args"])
        sa["autopilot"] = {**sa["autopilot"], "custody": "stopped"}
        self.store.set_fields("r_custody", start_args=sa)
        self._run_finished(lambda _r, _b: {"ok": False, "code": "check_failed", "detail": "fail"})
        h4 = self._open_h4()
        self.assertEqual(len(h4), 1)
        aa = self.store.get_run("r_custody")["start_args"]["autopilot"]["auto_accept"]
        self.assertEqual(aa["escalated_reason"], "custody:stopped")
        self.assertIn("custody:stopped", h4[0]["body"])

    def test_wi_d69febf5_head_code_blocks_continue_run(self):
        self._make_row("r_head")
        with mock.patch.object(autopilot, "_head_code", side_effect=[None, "dirty_worktree"]):
            self._run_finished(lambda _r, _b: {"ok": False, "code": "check_failed", "detail": "fail"})
        h4_all = self._open_h4()
        self.assertEqual(len(h4_all), 1)
        aa_head = self.store.get_run("r_head")["start_args"]["autopilot"]["auto_accept"]
        self.assertEqual(aa_head["escalated_reason"], "head_code:dirty_worktree")
        self.assertIn("head_code:dirty_worktree", h4_all[0]["body"])

    def test_wi_d69febf5_retry_rebase_preserves_gate_denials_across_ticks(self):
        self._make_row("r_rebase")
        sa_r = dict(self.store.get_run("r_rebase")["start_args"])
        sa_r["denials"] = [{"tool": "Bash", "class": "GATE", "kind": "push", "source": "hook"}]
        self.store.set_fields("r_rebase", start_args=sa_r)
        out1 = self._run_finished(lambda _r, _b: {"ok": False, "code": "main_moved", "detail": "moved"})
        self.assertEqual(out1["auto_accept_retries"][0]["action"], "retry_rebase")
        row1 = self.store.get_run("r_rebase")
        ap1 = row1["start_args"]["autopilot"]
        self.assertTrue(ap1["denials_gate_raised"])
        self.assertEqual(len([i for i in ap1["items"] if i]), 1)

        # Next tick hits check_failed: preserved denials_gate_raised must still block continue_run!
        out2 = self._run_finished(lambda _r, _b: {"ok": False, "code": "check_failed", "detail": "fail"})
        self.assertNotIn("auto_accept_retries", out2)
        self.assertEqual(self.store.get_run("r_rebase")["start_args"]["autopilot"]["auto_accept"]["escalated_reason"], "gate_raised")
        self.assertEqual(len(self._open_h4()), 1)

    def test_wi_d69febf5_retry_backoff_and_waiting_preserve_gate_denials_across_ticks(self):
        self._make_row("r_backoff")
        sa_b = dict(self.store.get_run("r_backoff")["start_args"])
        sa_b["denials"] = [{"tool": "Bash", "class": "GATE", "kind": "network", "source": "hook"}]
        self.store.set_fields("r_backoff", start_args=sa_b)
        out_b1 = self._run_finished(lambda _r, _b: {"ok": False, "code": "fetch_failed", "detail": "timeout"})
        self.assertEqual(out_b1["auto_accept_retries"][0]["action"], "retry_backoff")
        ap_b1 = self.store.get_run("r_backoff")["start_args"]["autopilot"]
        self.assertTrue(ap_b1["denials_gate_raised"])
        self.assertEqual(len(ap_b1["items"]), 1)

        # Subsequent tick in backoff window preserves denials_gate_raised and items
        self._run_finished(
            lambda _r, _b: {"ok": False, "code": "fetch_failed", "detail": "timeout"},
            now=self.now + dt.timedelta(seconds=30),
        )
        ap_b2 = self.store.get_run("r_backoff")["start_args"]["autopilot"]
        self.assertTrue(ap_b2["denials_gate_raised"])
        self.assertEqual(len(ap_b2["items"]), 1)


class SociableChainTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        env = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "CODEX_HOME": str(self.home / ".codex"),
            "LOOME_STATE_ROOT": str(self.sr),
            **GIT_ENV,
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("LOOME_PROJECT_CONFIG", None)
        self.store = RunStore(autopilot.default_db_path(self.sr))
        self.now = dt.datetime(2026, 12, 24, 2, 0, 0, tzinfo=dt.timezone.utc)

    def _make_loome_checkout(self, *, project_json: str | None = None, dev_json: str | None = None) -> tuple[Path, Path, str]:
        repo = self.tmp / "loome-checkout"
        (repo / "install").mkdir(parents=True)
        (repo / "core").mkdir(parents=True)
        (repo / "install" / "loome.py").write_text("# stub\n", encoding="utf-8")
        (repo / "core" / "router.md").write_text("# router\n", encoding="utf-8")
        if project_json is not None:
            p = repo / ".loome" / "config" / "project.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(project_json, encoding="utf-8")
        if dev_json is not None:
            p = repo / "dev" / "loome-project.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(dev_json, encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "init")
        base = _git(repo, "rev-parse", "main")
        wt_root = autopilot.ap_dir(self.sr) / "worktrees"
        wt_root.mkdir(parents=True, exist_ok=True)
        clone = wt_root / "r1"
        subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
        _git(clone, "remote", "remove", "origin")
        _git(clone, "checkout", "-q", "-b", "autopilot/x")
        (clone / "feature.py").write_text("x = 1\n", encoding="utf-8")
        _git(clone, "add", ".")
        _git(clone, "commit", "-q", "-m", "feat")
        return repo, clone, base

    def _create_ready_run(self, repo: Path, clone: Path, base: str, run_id: str = "r1") -> None:
        sa = {
            "autopilot": {
                "item": {"id": "wi-1"},
                "repo": str(repo),
                "branch": "autopilot/x",
                "base": base,
            },
        }
        self.store.create_run(
            run_id=run_id,
            kind="background",
            status="ready",
            worktree=str(clone),
            branch="autopilot/x",
            session_id="sess-1",
            work_item_ref="WI-d69febf5",
            start_args=sa,
        )

    def test_wi_d69febf5_malformed_project_json_fails_closed_even_with_dev_loome_project_json(self):
        repo, _clone, _base = self._make_loome_checkout(
            project_json="{not valid json",
            dev_json=json.dumps({
                "delivery": {
                    "project": "loome-checkout",
                    "repositories": {"loome-checkout": {"auto_accept": True}},
                },
            }),
        )
        policy = cfg_mod.resolve_repo_auto_accept(repo)
        self.assertFalse(policy["enabled"])
        self.assertFalse(autopilot._auto_accept_policy({"repo": str(repo)})["enabled"])

    def test_wi_d69febf5_real_finished_chain_skips_async_when_auto_accept_false(self):
        repo, clone, base = self._make_loome_checkout(
            project_json=json.dumps({
                "delivery": {
                    "project": "loome-checkout",
                    "repositories": {"loome-checkout": {"auto_accept": False}},
                },
            }),
        )
        self._create_ready_run(repo, clone, base)
        out = {
            "applied": [], "accepted": [], "manual": [], "cleaned": [],
            "items_opened": [], "denials": [], "warnings": [],
        }
        items = autopilot._Items(self.sr, None, self.now, None)
        with mock.patch.dict(os.environ, {"LOOME_SYNC_SELF_APPLY": ""}), \
                mock.patch.object(autopilot, "_launch_self_apply_async", side_effect=AssertionError("must not launch async")), \
                mock.patch.object(self_apply, "apply", side_effect=AssertionError("must not call apply")):
            autopilot._finished(
                self.sr, self.store, items, out,
                self_apply=self_apply.for_tick, now=self.now,
            )
        self.assertEqual(out["applied"], [])
        self.assertNotIn("active_maintenance", out)
        h4 = [i for i in hitl.list_items(self.sr, status="open") if i.get("gate") == "H4"]
        self.assertEqual(len(h4), 1)

    def test_wi_d69febf5_run_self_apply_exec_refuses_when_auto_accept_false(self):
        repo, _clone, base = self._make_loome_checkout(
            project_json=json.dumps({
                "delivery": {
                    "project": "loome-checkout",
                    "repositories": {"loome-checkout": {"auto_accept": False}},
                },
            }),
        )
        spec_path = self.tmp / "spec.json"
        out_path = self.tmp / "staging.json"
        spec_path.write_text(json.dumps({
            "state_root": str(self.sr),
            "repo": str(repo),
            "branch": "autopilot/x",
            "base_head": base,
            "staging_path": str(out_path),
            "result_path": str(self.tmp / "result.json"),
        }), encoding="utf-8")
        with mock.patch.object(self_apply, "apply", side_effect=AssertionError("must not call apply")):
            rc = autopilot._run_self_apply_exec(str(spec_path))
        self.assertEqual(rc, 1)
        res = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "auto_accept_disabled")

    def test_wi_d69febf5_real_finished_chain_runs_self_apply_and_recovers_when_enabled(self):
        repo, clone, base = self._make_loome_checkout(
            dev_json=json.dumps({
                "delivery": {
                    "project": "loome-checkout",
                    "repositories": {"loome-checkout": {"auto_accept": True}},
                },
            }),
        )
        self._create_ready_run(repo, clone, base)
        out = {
            "applied": [], "accepted": [], "manual": [], "cleaned": [],
            "items_opened": [], "denials": [], "warnings": [],
        }
        items = autopilot._Items(self.sr, None, self.now, None)
        with mock.patch.dict(os.environ, {"LOOME_SYNC_SELF_APPLY": "1"}), \
                mock.patch.object(self_apply, "apply", return_value={"ok": False, "code": "check_failed", "detail": "unit fail"}):
            autopilot._finished(
                self.sr, self.store, items, out,
                self_apply=self_apply.for_tick, now=self.now,
            )
        self.assertEqual(self.store.get_run("r1")["status"], "queued")
        self.assertEqual(out["auto_accept_retries"][0]["action"], "continue_run")
        self.assertEqual(out["auto_accept_retries"][0]["code"], "check_failed")
        self.assertEqual([i for i in hitl.list_items(self.sr, status="open") if i.get("gate") == "H4"], [])

    def test_wi_d69febf5_logical_repo_name_auto_accept_false_skips_sync_and_async_self_apply(self):
        repo, clone, base = self._make_loome_checkout(
            project_json=json.dumps({
                "delivery": {
                    "project": "loome-proj",
                    "repositories": {"loome": {"auto_accept": False}},
                },
            }),
            dev_json=json.dumps({
                "delivery": {
                    "project": "loome",
                    "repositories": {"loome": {"auto_accept": True}},
                },
            }),
        )
        sa = {
            "autopilot": {
                "item": {
                    "id": "wi-1",
                    "repos": [{"name": "loome", "repo": str(repo), "branch": "autopilot/x", "base": base}],
                },
                "repo": str(repo),
                "repos": [{"name": "loome", "repo": str(repo), "clone": str(clone), "branch": "autopilot/x", "base": base}],
                "branch": "autopilot/x",
                "base": base,
            },
        }
        self.store.create_run(
            run_id="r_logical",
            kind="background",
            status="ready",
            worktree=str(clone),
            branch="autopilot/x",
            session_id="sess-1",
            work_item_ref="WI-d69febf5",
            start_args=sa,
        )
        out = {
            "applied": [], "accepted": [], "manual": [], "cleaned": [],
            "items_opened": [], "denials": [], "warnings": [],
        }
        items = autopilot._Items(self.sr, None, self.now, None)
        with mock.patch.dict(os.environ, {"LOOME_SYNC_SELF_APPLY": "1"}), \
                mock.patch.object(autopilot, "_launch_self_apply_async", side_effect=AssertionError("must not launch async")), \
                mock.patch.object(self_apply, "apply", side_effect=AssertionError("must not call apply")):
            autopilot._finished(
                self.sr, self.store, items, out,
                self_apply=self_apply.for_tick, now=self.now,
            )
        self.assertEqual(out["applied"], [])
        self.assertNotIn("active_maintenance", out)
        h4 = [i for i in hitl.list_items(self.sr, status="open") if i.get("gate") == "H4"]
        self.assertEqual(len(h4), 1)

    def test_wi_d69febf5_run_self_apply_exec_respects_logical_repo_name_true(self):
        repo, _clone, base = self._make_loome_checkout(
            project_json=json.dumps({
                "delivery": {
                    "project": "loome-proj",
                    "repositories": {"loome": {"auto_accept": True}},
                },
            }),
        )
        spec_path = self.tmp / "spec_named.json"
        out_path = self.tmp / "staging_named.json"
        spec_path.write_text(json.dumps({
            "state_root": str(self.sr),
            "repo": str(repo),
            "repo_name": "loome",
            "branch": "autopilot/x",
            "base_head": base,
            "staging_path": str(out_path),
            "result_path": str(self.tmp / "result_named.json"),
        }), encoding="utf-8")
        with mock.patch.object(self_apply, "apply", return_value={"ok": True, "sha": "e" * 40}) as mock_apply:
            rc = autopilot._run_self_apply_exec(str(spec_path))
        self.assertEqual(rc, 0)
        mock_apply.assert_called_once_with(
            str(repo),
            "autopilot/x",
            origin="accepted",
            merge_lock_path=autopilot._self_apply_lock_path(self.sr),
            state_root=self.sr,
            repo_name="loome",
            work_item_ref=None,
        )
        res = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertTrue(res["ok"])

    def test_wi_a61cc431_non_loome_auto_accept_review_must_fix_uses_auto_accept_recovery(self):
        """WI-a61cc431: non-loome repo with auto_accept enabled routes accepted review_must_fix through _auto_accept_recovery."""
        repo = self.tmp / "non-loome-app"
        repo.mkdir()
        (repo / "app.py").write_text("v = 1\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "init")
        base = _git(repo, "rev-parse", "main")

        wt_root = autopilot.ap_dir(self.sr) / "worktrees"
        wt_root.mkdir(parents=True, exist_ok=True)
        clone = wt_root / "r-nonloome"
        subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
        _git(clone, "remote", "remove", "origin")
        _git(clone, "checkout", "-q", "-b", "autopilot/nl")
        (clone / "app.py").write_text("v = 2\n", encoding="utf-8")
        _git(clone, "add", ".")
        _git(clone, "commit", "-q", "-m", "feat")

        prompt = self.tmp / "nonloome-prompt.txt"
        prompt.write_text("Implement non-loome feature\n", encoding="utf-8")
        sa = {
            "cwd": str(clone),
            "prompt_file": str(prompt),
            "autopilot": {
                "item": {"id": "wi-nl"},
                "repo": str(repo),
                "branch": "autopilot/nl",
                "base": base,
            },
        }
        # session_id=None exercises allow_restart=True (only enabled via _auto_accept_recovery).
        self.store.create_run(
            run_id="r-nonloome", kind="background", status="ready",
            worktree=str(clone), branch="autopilot/nl", session_id=None,
            work_item_ref="WI-a61cc431", start_args=sa,
        )
        policy = cfg_mod.validate_auto_accept({
            "enabled": True,
            "max_retries": 2,
            "continue_on": ["review_must_fix"],
        })
        accept_fail = {
            "ok": False,
            "code": "review_must_fix",
            "detail": "1 must-fix: missing edge case",
            "review": "autopilot/reviews/r-nonloome.json",
        }
        items = autopilot._Items(self.sr, None, self.now, None)

        for expected_attempt in (1, 2):
            out = {
                "applied": [], "accepted": [], "manual": [], "cleaned": [],
                "items_opened": [], "denials": [], "warnings": [],
            }
            attempt_fail = {**accept_fail, "detail": f"1 must-fix: missing edge case {expected_attempt}"}
            with mock.patch.object(autopilot, "_auto_accept_policy", lambda _target: dict(policy)):
                autopilot._finished(
                    self.sr, self.store, items, out,
                    self_apply=self_apply.for_tick,
                    accept=lambda _repo, _br, _base, _wi, _f=attempt_fail: dict(_f),
                    now=self.now,
                )
            row = self.store.get_run("r-nonloome")
            self.assertEqual(row["status"], "queued")
            self.assertEqual(row["start_args"]["autopilot"]["resume"]["reason"], "restart")
            self.assertEqual(row["start_args"]["autopilot"]["auto_accept"]["continue_attempts"], expected_attempt)
            self.assertEqual(out["auto_accept_retries"][0]["action"], "continue_run")
            self.assertEqual(out["auto_accept_retries"][0]["code"], "review_must_fix")
            self.assertEqual(out["auto_accept_retries"][0]["attempt"], expected_attempt)
            self.assertEqual([i for i in hitl.list_items(self.sr, status="open") if i.get("gate") == "H4"], [])
            # Simulate runner finishing the restart attempt and hitting review_must_fix again.
            self.store.transition("r-nonloome", ["queued"], "ready")

        # 3rd failure exhausts max_retries=2 and escalates to H4 with auto_accept telemetry.
        out_exhaust = {
            "applied": [], "accepted": [], "manual": [], "cleaned": [],
            "items_opened": [], "denials": [], "warnings": [],
        }
        with mock.patch.object(autopilot, "_auto_accept_policy", lambda _target: dict(policy)):
            autopilot._finished(
                self.sr, self.store, items, out_exhaust,
                self_apply=self_apply.for_tick,
                accept=lambda _repo, _br, _base, _wi: dict(accept_fail),
                now=self.now,
            )
        h4 = [i for i in hitl.list_items(self.sr, status="open") if i.get("gate") == "H4"]
        self.assertEqual(len(h4), 1)
        aa = self.store.get_run("r-nonloome")["start_args"]["autopilot"]["auto_accept"]
        self.assertEqual(aa["escalated_reason"], "max_retries_exhausted")

        # Policy continue_on omitting review_must_fix escalates immediately without continuing.
        clone2 = wt_root / "r-nonloome-nocon"
        subprocess.run(["git", "clone", "-q", str(repo), str(clone2)], check=True)
        _git(clone2, "remote", "remove", "origin")
        _git(clone2, "checkout", "-q", "-b", "autopilot/nl2")
        (clone2 / "app.py").write_text("v = 3\n", encoding="utf-8")
        _git(clone2, "add", ".")
        _git(clone2, "commit", "-q", "-m", "feat2")
        self.store.create_run(
            run_id="r-nonloome-nocon", kind="background", status="ready",
            worktree=str(clone2), branch="autopilot/nl2", session_id="sess-nl2",
            work_item_ref="WI-a61cc431-2",
            start_args={
                "cwd": str(clone2),
                "prompt_file": str(prompt),
                "autopilot": {
                    "item": {"id": "wi-nl2"},
                    "repo": str(repo),
                    "branch": "autopilot/nl2",
                    "base": base,
                },
            },
        )
        policy_no_rmf = cfg_mod.validate_auto_accept({
            "enabled": True,
            "max_retries": 2,
            "continue_on": ["check_failed"],
        })
        out_nocon = {
            "applied": [], "accepted": [], "manual": [], "cleaned": [],
            "items_opened": [], "denials": [], "warnings": [],
        }
        with mock.patch.object(autopilot, "_auto_accept_policy", lambda _target: dict(policy_no_rmf)):
            autopilot._finished(
                self.sr, self.store, items, out_nocon,
                self_apply=self_apply.for_tick,
                accept=lambda _repo, _br, _base, _wi: dict(accept_fail),
                now=self.now,
            )
        self.assertNotIn("auto_accept_retries", out_nocon)
        self.assertEqual(self.store.get_run("r-nonloome-nocon")["status"], "ready")
        aa2 = self.store.get_run("r-nonloome-nocon")["start_args"]["autopilot"]["auto_accept"]
        self.assertEqual(aa2["escalated_reason"], "non_recoverable:review_must_fix")


class GenerationLatchTests(unittest.TestCase):
    """WI-cd882558 / D-a7075474 / D-9b711ba7: env-transient decoupling & generation optimistic lock."""

    def test_env_transient_codes_decoupled_from_non_retryable(self):
        for code in ("main_dirty", "main_not_synced", "fetch_failed"):
            self.assertNotIn(code, autopilot._AUTO_ACCEPT_NON_RETRYABLE)
            self.assertIn(code, autopilot._AUTO_ACCEPT_ENV_TRANSIENT_CODES)
            self.assertIn(code, autopilot._H4_BACKOFF_RETRY_CODES)
        self.assertIn("main_not_checked_out", autopilot._AUTO_ACCEPT_NON_RETRYABLE)

    def test_delivery_generation_tracks_all_five_inputs(self):
        base_target = [{"repo": "/r/a", "branch": "autopilot/x", "source_sha": "111", "target_sha": "aaa"}]
        base_env = {"/r/a": {"status": "ok", "target_sha": "aaa"}}
        g0 = autopilot._delivery_generation(base_target, h4_answer_id="", env_health_map=base_env)
        g_same = autopilot._delivery_generation(base_target, h4_answer_id="", env_health_map=base_env)
        self.assertEqual(g0, g_same)
        self.assertTrue(g0.startswith("sha256:"))

        variants = [
            ("repo", [{"repo": "/r/b", "branch": "autopilot/x", "source_sha": "111", "target_sha": "aaa"}], "", {"/r/b": {"status": "ok", "target_sha": "aaa"}}),
            ("source_sha", [{"repo": "/r/a", "branch": "autopilot/x", "source_sha": "222", "target_sha": "aaa"}], "", base_env),
            ("target_sha", [{"repo": "/r/a", "branch": "autopilot/x", "source_sha": "111", "target_sha": "bbb"}], "", {"/r/a": {"status": "ok", "target_sha": "bbb"}}),
            ("h4_answer_id", base_target, "H-12345678", base_env),
            ("env_health", base_target, "", {"/r/a": {"status": "main_not_synced", "target_sha": "aaa"}}),
        ]
        for label, targets, ans_id, env_map in variants:
            with self.subTest(changed=label):
                g_var = autopilot._delivery_generation(targets, h4_answer_id=ans_id, env_health_map=env_map)
                self.assertNotEqual(g0, g_var)

    def test_should_break_escalation_latch_matrix(self):
        ok_env = {"/r/a": {"status": "ok"}}
        dirty_env = {"/r/a": {"status": "main_dirty"}}

        # Same generation stays latched (idempotent noop).
        ap_same = {"auto_accept": {"escalated_reason": "max_retries_exhausted", "escalated_generation": "sha256:aaa"}}
        self.assertEqual(
            autopilot._should_break_escalation_latch(ap_same, current_generation="sha256:aaa", env_health_map=ok_env),
            (False, None),
        )
        # Changed generation breaks recoverable non-env latch.
        self.assertEqual(
            autopilot._should_break_escalation_latch(ap_same, current_generation="sha256:bbb", env_health_map=ok_env),
            (True, "generation_changed"),
        )
        # Legacy non-env latch without generation stays latched (D-a7075474 Q3).
        ap_legacy_non_env = {"auto_accept": {"escalated_reason": "max_retries_exhausted"}}
        self.assertEqual(
            autopilot._should_break_escalation_latch(ap_legacy_non_env, current_generation="sha256:bbb", env_health_map=ok_env),
            (False, None),
        )
        # Env-transient latches stay latched while env is still unhealthy, break once ok.
        for reason in ("env_blocked:main_not_synced", "main_not_synced", "non_retryable:main_dirty", "fetch_retries_exhausted"):
            with self.subTest(env_reason=reason):
                ap_env = {"auto_accept": {"escalated_reason": reason, "escalated_generation": "sha256:aaa"}}
                self.assertEqual(
                    autopilot._should_break_escalation_latch(ap_env, current_generation="sha256:bbb", env_health_map=dirty_env),
                    (False, None),
                )
                self.assertEqual(
                    autopilot._should_break_escalation_latch(ap_env, current_generation="sha256:aaa", env_health_map=ok_env),
                    (True, "env_recovered"),
                )
        # Hard-gate / post-merge / outcome_asks / main_not_checked_out NEVER break.
        for reason in ("hard_gate:safety_path_requires_human", "post_merge_sha", "outcome_asks:blocked", "non_retryable:main_not_checked_out"):
            with self.subTest(non_breakable=reason):
                ap_hg = {"auto_accept": {"escalated_reason": reason, "escalated_generation": "sha256:aaa"}}
                self.assertEqual(
                    autopilot._should_break_escalation_latch(ap_hg, current_generation="sha256:bbb", env_health_map=ok_env),
                    (False, None),
                )

    def test_close_obsolete_unlocks_legacy_main_not_synced_only_when_env_recovers(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        sr = root / "state"
        sr.mkdir()
        repo = root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True, capture_output=True)
        (repo / "f.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
        base_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "-C", str(repo), "checkout", "-b", "autopilot/WI-env"], check=True, capture_output=True)
        (repo / "f.txt").write_text("feat\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "feat"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "checkout", "main"], check=True, capture_output=True)

        # Simulate main_not_synced: origin/main points to a different commit.
        subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", base_sha], check=True, capture_output=True)
        (repo / "other.txt").write_text("ahead\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "ahead"], check=True, capture_output=True)
        ahead_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

        store = RunStore(sr / "runs.db")
        store.create_run(
            run_id="r-env-legacy", task_type="dev", kind="background", status="ready",
            worktree=str(repo), branch="autopilot/WI-env", work_item_ref="WI-env",
            start_args={"autopilot": {
                "repo": str(repo), "branch": "autopilot/WI-env", "base": base_sha, "base_branch": "main",
                "processed": "ready", "phase": "settled",
                "auto_accept": {"escalated_reason": "non_retryable:main_not_synced"},
            }},
        )
        h4 = hitl.open_item(
            sr, hitl_type="permission_admin", title="H4",
            body="It was not applied automatically: main_not_synced (differ);",
            choices=["accept", "rework"], recommended="accept", urgency="normal",
            origin={"kind": "run", "mode": "question", "run_id": "r-env-legacy", "failure_code": "main_not_synced"},
            work_item_id="WI-env",
            gate="H4", human_review_required=True,
        )

        # While origin/main is still out of sync -> latch holds (no requeue) and legacy H4 migrates to ops_recovery.
        out1 = {"closed_questions": [], "requeued": [], "cleaned": []}
        autopilot._close_obsolete(sr, store, out1)
        self.assertEqual(out1["requeued"], [])
        self.assertEqual(hitl.get(sr, h4["id"])["close_reason"], "migrated_ops_recovery")
        self.assertTrue(any(r.get("dedupe_key") == f"legacy:{h4['id']}" for r in hitl.list_ops_recovery(sr, status="open")))

        # Sync origin/main -> env recovers -> latch breaks automatically & run requeues.
        subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", ahead_sha], check=True, capture_output=True)
        out2 = {"closed_questions": [], "requeued": [], "cleaned": []}
        autopilot._close_obsolete(sr, store, out2)
        self.assertEqual(out2["requeued"], [{"run_id": "r-env-legacy", "reason": "h4_recovery:env_recovered"}])
        self.assertEqual([i for i in hitl.list_items(sr, status="open") if i["id"] == h4["id"]], [])
        after_ap = store.get_run("r-env-legacy")["start_args"]["autopilot"]
        self.assertNotIn("auto_accept", after_ap)
        self.assertNotIn("processed", after_ap)


if __name__ == "__main__":
    unittest.main()
