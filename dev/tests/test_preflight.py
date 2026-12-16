"""IT-66326755.AC1: an unusable model, login, billing state or network is found before a run starts.

Fake HOME, temporary state root, fake adapters and stub CLIs; no real agent, account or network is touched.
Cases come from the real run history: unsupported Codex model (code `model_not_found`), a Claude subscription
rejected before any work (no code), a failed `git fetch` that used a stale base.
"""

from __future__ import annotations

import datetime
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import autopilot  # noqa: E402
import env_health  # noqa: E402
import quota_runs  # noqa: E402
import test_autopilot_tick as tick_tests  # noqa: E402
import test_quota_runs as qr  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.runner.port import Preflight, RunnerResult  # noqa: E402

NOW = qr.NOW
MIN = datetime.timedelta(minutes=1)
CONFIG_FAIL = Preflight(False, "config", "model_unsupported")
NET_FAIL = Preflight(False, "transient", "network")


def rejected(code="model_not_found", **kw):
    """A run the host turned down before it did anything (session id only)."""
    kw = {"text": "", "session_id": "s-rej", **kw}
    return RunnerResult(status="failed", is_error=True, exit_code=1, error_code=code,
                        error_message="rejected", **kw)


class PreflightBase(qr.Base):
    def setUp(self):
        super().setUp()
        self.cfg["preflight"] = {"enabled": True, "backoff_min": [5, 40], "owner_after_min": 60}
        self.checks, self.seen = {}, []
        runners = quota_runs.discover_runners(self.adapters)
        for host, runner in runners.items():
            runner.preflight = self._check_for(host)
        patch = mock.patch.object(quota_runs, "discover_runners", return_value=runners)
        patch.start()
        self.addCleanup(patch.stop)

    def _check_for(self, host):
        def check(request):
            self.seen.append((host, request.model))
            got = self.checks.get(host)
            if isinstance(got, Exception):
                raise got
            return got or Preflight()
        return check

    def row(self, out):
        return self.store().get_run(out["run"]["run_id"])


class CheckBeforeLaunchTest(PreflightBase):
    def test_failed_check_fails_over_to_another_pool_when_not_pinned(self):
        self.checks["hosta"] = CONFIG_FAIL
        self.set_plan([{"out": {"text": "done", "session_id": "s"}}])
        row = self.row(self.start())
        self.assertEqual([c["host"] for c in self.calls()], ["hostb"])
        self.assertEqual((row["status"], row["pool"], row["attempts"]), ("ready", "pb", 0))
        self.assertEqual(env_health.blocked(self.state, "pool:pa", NOW)["cause"], "model_unsupported")

    def test_pinned_pool_waits_with_environment_reason_and_no_charge(self):
        self.checks["hosta"] = NET_FAIL
        out = self.start(pool="pa")
        row = self.row(out)
        self.assertEqual(self.calls(), [])
        self.assertEqual((row["status"], row["wait_reason"], row["error_detail"], row["attempts"]),
                         ("waiting", "environment", "network", 0))
        self.assertEqual(row["resume_after"], qr.iso(NOW + 5 * MIN))
        self.assertIsNone(row["host"])
        self.assertEqual(self.store().count("background"), 0)  # no slot stays held

    def test_row_launches_once_the_check_passes_and_is_never_charged(self):
        self.checks["hosta"] = NET_FAIL
        rid = self.row(self.start(pool="pa"))["run_id"]
        self.assertEqual(self.resume(NOW + 2 * MIN, dry_run=True)["due"], [])
        self.checks["hosta"] = None
        self.set_plan([{"out": {"text": "done", "session_id": "s"}}])
        self.assertTrue(self.resume(NOW + 6 * MIN)["resumed"]["started"])
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["attempts"], row["pool"]), ("ready", 0, "pa"))
        self.assertEqual([c["host"] for c in self.calls()], ["hosta"])

    def test_back_off_grows_and_is_bounded(self):
        self.checks["hosta"] = NET_FAIL
        rid = self.row(self.start(pool="pa"))["run_id"]
        def due():
            return datetime.datetime.strptime(self.store().get_run(rid)["resume_after"], "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.timezone.utc)
        delays = []
        for _ in range(5):
            at = due()
            self.resume(at)
            delays.append(int((due() - at) / MIN))
        self.assertEqual(delays, [10, 20, 40, 40, 40])
        self.assertEqual(self.store().get_run(rid)["attempts"], 0)

    def test_every_pool_failing_waits_instead_of_running(self):
        self.checks.update(hosta=CONFIG_FAIL, hostb=NET_FAIL)
        row = self.row(self.start())
        self.assertEqual(self.calls(), [])
        self.assertEqual((row["status"], row["wait_reason"], row["attempts"]), ("waiting", "environment", 0))

    def test_a_check_that_raises_never_blocks_a_launch(self):
        self.checks["hosta"] = RuntimeError("check crashed")
        self.set_plan([{"out": {"text": "done", "session_id": "s"}}])
        self.assertEqual(self.row(self.start())["status"], "ready")
        self.assertEqual([c["host"] for c in self.calls()], ["hosta"])

    def test_disabled_or_missing_check_behaves_as_before(self):
        self.checks["hosta"] = CONFIG_FAIL
        self.cfg["preflight"]["enabled"] = False
        self.assertEqual(self.row(self.start())["status"], "ready")
        self.assertEqual(self.seen, [])
        self.cfg["preflight"]["enabled"] = True
        del quota_runs.discover_runners(self.adapters)["hosta"].preflight
        self.set_plan([])
        self.assertEqual(self.row(self.start())["status"], "ready")

    def test_resumed_session_waits_when_its_pool_fails_the_check(self):
        rid = self.stop_for_quota()["run"]["run_id"]
        self.checks["hosta"] = NET_FAIL
        self.cfg["pools"]["pb"]["enabled"] = False
        out = self.resume(NOW + 3 * datetime.timedelta(hours=1))["resumed"]
        row = self.store().get_run(rid)
        self.assertFalse(out["started"])
        self.assertEqual((row["status"], row["wait_reason"], row["attempts"], row["session_id"]),
                         ("waiting", "environment", 0, "sess-1"))


class RememberedRejectionTest(PreflightBase):
    """No structural check proves a model or billing state; the last structural rejection is remembered."""

    def run_with(self, results, **kw):
        with mock.patch.object(quota_runs, "_execute", side_effect=results) as run:
            return self.start(**kw), run

    def test_rejected_model_waits_instead_of_manual_and_is_remembered(self):
        out, run = self.run_with([rejected()], pool="pa")
        row = self.row(out)
        self.assertEqual((row["status"], row["wait_reason"], row["error_detail"], row["attempts"], row["host"]),
                         ("waiting", "environment", "model_not_found", 0, None))
        again, run2 = self.run_with([], pool="pa")  # remembered: nothing is launched
        self.assertEqual(run2.call_count, 0)
        self.assertEqual(self.row(again)["wait_reason"], "environment")

    def test_rejected_model_fails_over_when_another_pool_may_run(self):
        out, run = self.run_with([rejected(), RunnerResult("done", session_id="s2")])
        self.assertEqual([c.args[0].host for c in run.call_args_list], ["hosta", "hostb"])
        self.assertEqual((self.row(out)["status"], self.row(out)["pool"]), ("ready", "pb"))

    def test_a_run_that_worked_keeps_todays_handling(self):
        worked = rejected(text="partial", tool_calls=("Bash",))
        out, _ = self.run_with([worked], pool="pa")
        row = self.row(out)
        self.assertEqual((row["status"], row["error_code"]), ("manual", "model_not_found"))

    def test_unexplained_failure_before_any_work_is_transient(self):
        msg = "Claude Code can't use your Claude subscription"
        nothing = RunnerResult(msg, status="failed", is_error=True, exit_code=1, error_message=msg,
                               session_id="s", cost_usd=0.0, usage={"input_tokens": 0})
        out, _ = self.run_with([nothing], pool="pa")
        row = self.row(out)
        self.assertEqual((row["status"], row["wait_reason"], row["attempts"]), ("waiting", "environment", 0))
        self.assertEqual(env_health.entries(self.state)["pool:pa"]["kind"], "transient")

    def test_unexplained_failure_after_work_stays_manual(self):
        msg = "tool exploded"
        worked = RunnerResult(msg, status="failed", is_error=True, exit_code=1, error_message=msg,
                              session_id="s", cost_usd=0.02)
        out, _ = self.run_with([worked], pool="pa")
        self.assertEqual(self.row(out)["status"], "manual")

    def test_a_good_run_forgets_the_rejection(self):
        out, _ = self.run_with([rejected()], pool="pa")
        env_health.entries(self.state)["pool:pa"]
        at = NOW + 6 * MIN
        with mock.patch.object(quota_runs, "_execute", return_value=RunnerResult("done", session_id="s")):
            self.resume(at)
        self.assertNotIn("pool:pa", env_health.entries(self.state))
        self.assertEqual(self.row(out)["status"], "ready")


class HealthStoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sr = Path(tmp.name)
        self.cfg = {"preflight": {"backoff_min": [5, 20], "owner_after_min": 60}}

    def test_same_cause_grows_the_back_off_and_a_new_cause_restarts_it(self):
        first = env_health.report(self.sr, "pool:x", "transient", "network", "check", NOW, self.cfg)
        second = env_health.report(self.sr, "pool:x", "transient", "network", "check", NOW + 5 * MIN, self.cfg)
        self.assertEqual((first["failures"], second["failures"]), (1, 2))
        self.assertEqual(second["since"], first["since"])
        other = env_health.report(self.sr, "pool:x", "config", "logged_out", "check", NOW + 6 * MIN, self.cfg)
        self.assertEqual(other["failures"], 1)

    def test_a_passing_check_clears_only_what_a_check_found(self):
        env_health.report(self.sr, "pool:x", "config", "model_not_found", "run", NOW, self.cfg)
        env_health.clear(self.sr, "pool:x", source="check")
        self.assertIn("pool:x", env_health.entries(self.sr))
        env_health.clear(self.sr, "pool:x")
        self.assertNotIn("pool:x", env_health.entries(self.sr))

    def test_settings_default_and_validation(self):
        self.assertEqual(env_health.settings({}), {"enabled": True, "backoff_min": (5.0, 60.0), "owner_after_min": 60.0})
        import scheduling
        base = qr.sched_config()
        self.assertEqual(scheduling.validate_config({**base, "preflight": {"enabled": True, "backoff_min": [1, 2]}}), [])
        for bad in ({"enabled": "yes"}, {"backoff_min": [5]}, {"backoff_min": [9, 3]}, {"owner_after_min": -1},
                    {"unknown": 1}):
            with self.subTest(bad=bad):
                self.assertTrue(scheduling.validate_config({**base, "preflight": bad}))


class OwnerItemTest(tick_tests.Base):
    """One owner item per pool and cause; none for a short transient failure; it closes by itself."""

    def setUp(self):
        super().setUp()
        self.cfg = {"preflight": {"backoff_min": [5, 20], "owner_after_min": 60}}
        self.items = autopilot._Items(self.sr, {}, NOW)

    def run_phase(self, at):
        out = {"items_opened": []}
        autopilot._environment_items(self.sr, autopilot._Items(self.sr, {}, at), self.cfg, at, out)

    def report(self, kind, cause, at):
        return env_health.report(self.sr, "pool:codex", kind, cause, "run", at, self.cfg)

    def test_two_runs_with_the_same_config_cause_raise_one_item(self):
        self.report("config", "model_not_found", NOW)
        self.report("config", "model_not_found", NOW + 5 * MIN)
        self.run_phase(NOW + 6 * MIN)
        self.run_phase(NOW + 7 * MIN)
        items = self.open_items("H6")
        self.assertEqual(len(items), 1)
        self.assertIn("model_not_found", items[0]["title"])

    def test_item_closes_when_the_problem_is_gone_and_a_new_cause_gets_its_own(self):
        self.report("config", "model_not_found", NOW)
        self.run_phase(NOW)
        self.report("config", "logged_out", NOW + 10 * MIN)
        self.run_phase(NOW + 10 * MIN)
        self.assertEqual([i["title"] for i in self.open_items("H6")][0].count("logged_out"), 1)
        self.assertEqual(len(self.open_items("H6")), 1)
        env_health.clear(self.sr, "pool:codex")
        self.run_phase(NOW + 20 * MIN)
        self.assertEqual(self.open_items("H6"), [])
        self.assertNotIn("pool:codex", env_health.entries(self.sr))

    def test_transient_failure_raises_nothing_until_it_lasts_past_the_limit(self):
        self.report("transient", "network", NOW)
        self.run_phase(NOW + 30 * MIN)
        self.assertEqual(self.open_items("H6"), [])
        self.report("transient", "network", NOW + 65 * MIN)
        self.run_phase(NOW + 65 * MIN)
        self.assertEqual(len(self.open_items("H6")), 1)

    def test_a_tick_with_an_environment_item_does_not_trip_on_it(self):
        self.report("config", "model_not_found", NOW)
        out = self.tick(now=NOW)
        self.assertEqual(out["errors"], [])
        self.assertEqual(len(self.open_items("H6")), 1)


class FetchFailureTest(tick_tests.Base):
    """A failed `git fetch` must not start a run on the stale remote ref, and is not a preparation failure."""

    def items(self, n=1):
        return [{"id": f"i{k}", "alias": f"IN-{k}", "title": f"t{k}", "kind": "feature", "summary": None,
                 "repos": ["r"]} for k in range(1, n + 1)]

    def broken_repo(self):
        repo = self.make_repo()
        subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin", str(self.tmp / "gone.git")], check=True)
        return repo

    def go(self, repo, at):
        return self.tick(now=at, intake_ready=lambda: self.items(), intake_start=self.start_hook,
                         resolve_repo=lambda n: repo)

    def start_hook(self, item_id, key):
        self.started_items.append((item_id, key))

    def test_remote_base_refuses_a_stale_ref(self):
        repo = self.broken_repo()
        with self.assertRaises(autopilot.AutopilotError) as caught:
            autopilot._remote_base(repo)
        self.assertEqual(caught.exception.code, "fetch_failed")

    def test_item_is_skipped_uncounted_and_not_retried_inside_the_back_off(self):
        repo = self.broken_repo()
        out = self.go(repo, NOW)
        self.assertEqual(out["skipped"], [{"item": "i1", "reason": "fetch_failed"}])
        self.assertEqual((self.store().list_runs(kind="background"), self.started_items, self.launched), ([], [], []))
        self.assertEqual(autopilot._load_failures(self.sr), {})
        fetches = []
        real = autopilot._git

        def spy(repo_, *args, **kw):
            fetches.append(args[0])
            return real(repo_, *args, **kw)

        with mock.patch.object(autopilot, "_git", side_effect=spy):
            again = self.go(repo, NOW + MIN)
            self.assertEqual(again["skipped"], [{"item": "i1", "reason": "fetch_failed"}])
            self.assertNotIn("fetch", fetches)
            self.go(repo, NOW + 10 * MIN)
            self.assertIn("fetch", fetches)

    def test_working_fetch_clears_the_failure(self):
        repo = self.broken_repo()
        self.go(repo, NOW)
        subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin", str(self.tmp / "repo-origin.git")], check=True)
        self.go(repo, NOW + 10 * MIN)
        self.assertEqual(len(self.launched), 1)
        self.assertEqual(env_health.entries(self.sr), {})


def stub_cli(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class AdapterChecksTest(unittest.TestCase):
    """Per-host checks run read-only CLI commands (stubbed here) and read only structural fields."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.tmp / "home"), "CODEX_HOME": str(self.tmp / "ch"),
                                           "PATH": f"{self.bin}{os.pathsep}/usr/bin{os.pathsep}/bin",
                                           "LOOME_CLAUDE_BIN": ""})
        env.start()
        self.addCleanup(env.stop)
        runners = quota_runs.discover_runners(REPO / "adapters")
        self.claude, self.codex = runners["claude-code"], runners["codex"]
        from core.runner.port import RunnerRequest
        self.request = lambda model="": RunnerRequest(prompt="p", cwd=self.tmp, model=model)

    def test_codex_logged_out_is_a_config_failure(self):
        stub_cli(self.bin, "codex", 'case "$1 $2" in "login status") echo "not logged in" >&2; exit 1;; esac\nexit 2\n')
        got = self.codex.preflight(self.request())
        self.assertEqual((got.ok, got.kind, got.cause), (False, "config", "logged_out"))

    def test_codex_model_outside_the_catalog_is_a_config_failure(self):
        catalog = json.dumps({"models": [{"slug": "gpt-a"}, {"slug": "gpt-b"}]})
        stub_cli(self.bin, "codex", f'case "$1 $2" in "login status") exit 0;; "debug models") echo \'{catalog}\'; exit 0;; esac\nexit 2\n')
        self.assertEqual(self.codex.preflight(self.request("gpt-a")), Preflight())
        self.assertEqual(self.codex.preflight(self.request()), Preflight())
        got = self.codex.preflight(self.request("gpt-6.x-astra"))
        self.assertEqual((got.ok, got.kind, got.cause), (False, "config", "model_unsupported"))

    def test_codex_unreadable_answers_do_not_block(self):
        stub_cli(self.bin, "codex", 'case "$1 $2" in "login status") exit 0;; "debug models") echo nonsense; exit 0;; esac\nexit 2\n')
        self.assertTrue(self.codex.preflight(self.request("gpt-6.x-astra")).ok)
        (self.bin / "codex").unlink()
        self.assertTrue(self.codex.preflight(self.request("gpt-6.x-astra")).ok)

    def test_claude_logged_out_is_a_config_failure_and_no_account_data_is_kept(self):
        stub_cli(self.bin, "claude", 'echo \'{"loggedIn": false, "email": "someone@example.test"}\'\n')
        got = self.claude.preflight(self.request())
        self.assertEqual((got.ok, got.kind, got.cause), (False, "config", "logged_out"))
        self.assertNotIn("example.test", repr(got))
        stub_cli(self.bin, "claude", 'echo \'{"loggedIn": true}\'\n')
        self.assertTrue(self.claude.preflight(self.request()).ok)
        stub_cli(self.bin, "claude", "echo garbage\n")
        self.assertTrue(self.claude.preflight(self.request()).ok)


if __name__ == "__main__":
    unittest.main()
