"""IT-66326755.AC1: an unusable model, login, billing state or network is found before a run starts.

Fake HOME, temporary state root, fake adapters and stub CLIs; no real agent, account or network is touched.
Cases come from the real run history: unsupported Codex model (code `model_not_found`), a Claude subscription
rejected before any work (no code), a failed `git fetch` that used a stale base.
"""

from __future__ import annotations

import datetime
import json
import os
import random
import stat
import subprocess
import sys
import tempfile
import time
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
        self.assertNotIn("pool:pa", env_health.entries(self.state))  # one row's uncoded evidence never blocks the pool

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

    def report(self, kind, cause, at, source="check"):
        return env_health.report(self.sr, "pool:codex", kind, cause, source, at, self.cfg)

    def _open_env_ops(self):
        return [r for r in hitl.list_ops_recovery(self.sr, status="open")
                if r.get("source") == "autopilot:env_health"]

    def test_two_runs_with_the_same_config_cause_raise_one_item(self):
        self.report("config", "logged_out", NOW)
        self.report("config", "logged_out", NOW + 5 * MIN)
        self.run_phase(NOW + 6 * MIN)
        self.run_phase(NOW + 7 * MIN)
        items = self.open_items("H6")
        self.assertEqual(len(items), 1)
        self.assertIn("logged_out", items[0]["title"])

    def test_item_closes_when_the_problem_is_gone_and_a_new_cause_gets_its_own(self):
        self.report("config", "model_unsupported", NOW)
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
        self.assertEqual(self._open_env_ops(), [])
        self.report("transient", "network", NOW + 65 * MIN)
        self.run_phase(NOW + 65 * MIN)
        self.assertEqual(len([r for r in hitl.list_ops_recovery(self.sr, status="open") if r.get("source") == "autopilot:env_health"]), 1)

    def test_a_tick_with_an_environment_item_does_not_trip_on_it(self):
        self.report("config", "logged_out", NOW)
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
            self.assertNotIn("ls-remote", fetches)
            self.go(repo, NOW + 10 * MIN)
            self.assertIn("ls-remote", fetches)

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

    def test_codex_never_asks_for_the_model_catalog(self):
        """The catalog lists the very model an account rejects, and costs time while a slot is held."""
        marker = self.tmp / "debug-called"
        stub_cli(self.bin, "codex", f'case "$1" in login) exit 0;; debug) touch {marker}; exit 0;; esac\nexit 2\n')
        self.assertEqual(self.codex.preflight(self.request("gpt-6.x-astra")), Preflight())
        self.assertFalse(marker.exists())

    def test_codex_unreadable_answers_do_not_block(self):
        (self.bin / "codex").unlink(missing_ok=True)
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

    def test_antigravity_preflight_checks_binary_without_running_cli(self):
        agy = quota_runs.discover_runners(REPO / "adapters")["antigravity"]
        marker = self.tmp / "agy-ran"
        stub_cli(self.bin, "agy", f"touch {marker}\nexit 0\n")
        with mock.patch.dict(os.environ, {"LOOME_AGY_BIN": ""}):
            self.assertTrue(agy.preflight(self.request()).ok)
            self.assertFalse(marker.exists())
        # Bare binary name in LOOME_AGY_BIN resolves via PATH (not CWD).
        with mock.patch.dict(os.environ, {"LOOME_AGY_BIN": "agy"}):
            self.assertTrue(agy.preflight(self.request()).ok)
            self.assertFalse(marker.exists())
        cwd_before = os.getcwd()
        try:
            os.chdir(self.bin)
            with mock.patch.dict(os.environ, {"LOOME_AGY_BIN": "agy", "PATH": ""}):
                got = agy.preflight(self.request())
                self.assertEqual((got.ok, got.kind, got.cause), (False, "config", "binary_missing"))
        finally:
            os.chdir(cwd_before)
        with mock.patch.dict(os.environ, {"LOOME_AGY_BIN": ""}):
            (self.bin / "agy").unlink()
            got = agy.preflight(self.request())
            self.assertEqual((got.ok, got.kind, got.cause), (False, "config", "binary_missing"))


class Retention(PreflightBase):
    """Review items PF1, PF2, PF4..PF8 and the minor ones (IT-66326755)."""

    def test_pf1_a_rejected_model_is_transient_and_its_item_does_not_promise_it_cannot_clear(self):
        with mock.patch.object(quota_runs, "_execute", return_value=rejected()):
            self.start(pool="pa")
        self.assertEqual(env_health.entries(self.state)["pool:pa"]["kind"], "transient")
        sr = self.state
        for at, expect in ((NOW + 5 * MIN, 0), (NOW + 70 * MIN, 1)):
            env_health.report(sr, "pool:pa", "transient", "model_not_found", "run", at, self.cfg)
            autopilot._environment_items(sr, autopilot._Items(sr, {}, at), self.cfg, at, {})
            ops = [r for r in hitl.list_ops_recovery(sr, status="open") if r.get("source") == "autopilot:env_health"]
            self.assertEqual(len(ops), expect)
        detail = [r for r in hitl.list_ops_recovery(sr, status="open") if r.get("source") == "autopilot:env_health"][0]["detail"]
        self.assertNotIn("does not fix", detail)

    def test_pf1_accept_reject_accept_within_minutes_opens_no_items(self):
        sr = self.state
        for n in range(3):
            at = NOW + 2 * n * MIN
            env_health.report(sr, "pool:pa", "transient", "model_not_found", "run", at, self.cfg)
            autopilot._environment_items(sr, autopilot._Items(sr, {}, at), self.cfg, at, {})
            env_health.clear(sr, "pool:pa")
            autopilot._environment_items(sr, autopilot._Items(sr, {}, at + MIN), self.cfg, at + MIN, {})
        self.assertEqual(hitl.list_items(sr, status=None), [])

    def test_pf2_a_successful_resume_clears_the_record(self):
        self.stop_for_quota()
        env_health.report(self.state, "pool:pa", "transient", "model_not_found", "run", NOW, self.cfg)
        self.set_plan([{"out": {"text": "done", "session_id": "sess-1"}}])
        self.cfg["pools"]["pb"]["enabled"] = False
        self.resume(NOW + 3 * datetime.timedelta(hours=1))
        self.assertNotIn("pool:pa", env_health.entries(self.state))

    def test_pf4_a_pinned_run_only_uses_its_pool_after_an_environment_wait(self):
        self.checks["hostb"] = NET_FAIL
        rid = self.row(self.start(pool="pb"))["run_id"]
        self.checks["hostb"] = None
        self.set_plan([{"out": {"text": "done", "session_id": "s"}}])
        self.resume(NOW + 6 * MIN)
        self.assertEqual([c["host"] for c in self.calls()], ["hostb"])
        self.assertEqual(self.store().get_run(rid)["pool"], "pb")

    def test_pf5_without_auto_continue_the_row_goes_manual(self):
        self.cfg["auto_continue"]["enabled"] = False
        self.checks["hosta"] = NET_FAIL
        row = self.row(self.start(pool="pa"))
        self.assertEqual(row["status"], "manual")
        self.assertIsNone(row["wait_reason"])

    def test_pf6_an_uncoded_zero_cost_failure_retries_a_few_times_then_goes_manual(self):
        uncoded = RunnerResult("no subscription", status="failed", is_error=True, exit_code=1,
                               error_message="no subscription", session_id="s", cost_usd=0.0)
        with mock.patch.object(quota_runs, "_execute", return_value=uncoded):
            rid = self.row(self.start(pool="pa"))["run_id"]
            self.assertEqual(self.store().get_run(rid)["status"], "waiting")
            self.assertEqual(env_health.entries(self.state), {})  # one row's evidence never blocks the pool
            at = NOW
            for _ in range(5):
                row = self.store().get_run(rid)
                if row["status"] != "waiting":
                    break
                at = datetime.datetime.strptime(row["resume_after"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
                self.resume(at)
        self.assertEqual(self.store().get_run(rid)["status"], "manual")
        self.assertEqual(self.store().get_run(rid)["attempts"], 0)
        with mock.patch.object(quota_runs, "_execute", return_value=RunnerResult("done", session_id="s")) as run:
            self.start(pool="pa")
            self.assertEqual(run.call_count, 1)

    def test_pf7_disabled_gives_the_old_behaviour(self):
        self.cfg["preflight"]["enabled"] = False
        self.checks["hosta"] = CONFIG_FAIL
        with mock.patch.object(quota_runs, "_execute", return_value=rejected()) as run:
            row = self.row(self.start())
        self.assertEqual((run.call_count, row["status"], row["error_code"]), (1, "manual", "model_not_found"))
        self.assertEqual((self.seen, env_health.entries(self.state)), ([], {}))

    def test_pf8_a_rejected_resume_waits_keeping_its_session_and_charging_nothing(self):
        rid = self.stop_for_quota()["run"]["run_id"]
        self.cfg["pools"]["pb"]["enabled"] = False
        with mock.patch.object(quota_runs, "_execute", return_value=rejected(session_id="sess-1")):
            self.resume(NOW + 3 * datetime.timedelta(hours=1))
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["wait_reason"], row["attempts"], row["session_id"], row["host"]),
                         ("waiting", "environment", 0, "sess-1", "hosta"))

    def test_pf8_a_rejected_handoff_restores_the_original_session(self):
        rid = self.stop_for_quota()["run"]["run_id"]
        self.checks["hostb"] = NET_FAIL
        self.resume(NOW + 30 * MIN)  # before the reset: the only way out is a handoff to pb
        row = self.store().get_run(rid)
        self.assertEqual((row["pool"], row["session_id"], row["wait_reason"], row["attempts"]), ("pa", "sess-1", "quota", 0))
        self.assertEqual(row["start_args"]["startup_failures"][-1], {"pool": "pb", "error": "environment"})

    def test_a_result_file_stops_the_environment_wait(self):
        (self.work / ".loome-result.json").write_text("{}")
        with mock.patch.object(quota_runs, "_execute", return_value=rejected()):
            row = self.row(self.start(pool="pa"))
        self.assertEqual(row["status"], "manual")
        self.assertEqual(env_health.entries(self.state), {})

    def test_an_unsuitable_fallback_does_not_hide_the_environment_failure(self):
        from core.runner.port import UnsupportedRequest
        self.checks["hosta"] = NET_FAIL
        runners = quota_runs.discover_runners(self.adapters)
        with mock.patch.object(runners["hostb"], "build_argv", side_effect=UnsupportedRequest("no")):
            row = self.row(self.start(write_access=False))
        self.assertEqual((row["status"], row["wait_reason"]), ("waiting", "environment"))

    def test_failures_while_the_scope_is_blocked_are_not_counted(self):
        cfg = self.cfg
        first = env_health.report(self.state, "pool:pa", "transient", "x", "run", NOW, cfg)
        again = env_health.report(self.state, "pool:pa", "transient", "x", "run", NOW + MIN, cfg)
        self.assertEqual((first["failures"], again["failures"], again["until"]), (1, 1, first["until"]))

    def test_a_changed_pool_model_takes_effect_at_once(self):
        with mock.patch.object(quota_runs, "_execute", return_value=rejected()):
            self.start(pool="pa")
        self.cfg["pools"]["pa"]["model"] = "m-new"
        with mock.patch.object(quota_runs, "_execute", return_value=RunnerResult("done", session_id="s")) as run:
            self.start(pool="pa")
        self.assertEqual(run.call_count, 1)

    def test_a_passing_check_is_not_repeated_within_a_few_minutes(self):
        self.set_plan([{"out": {"text": "a"}}, {"out": {"text": "b"}}, {"out": {"text": "c"}}])
        self.start(pool="pa")
        quota_runs_now = NOW + 2 * MIN
        quota_runs.start_run(self.state, self.cfg, cwd=str(self.work), prompt_file=str(self.prompt), task_type="implement",
                             pool="pa", now=quota_runs_now, rng=__import__("random").Random(1), root=self.adapters)
        self.assertEqual(len([s for s in self.seen if s[0] == "hosta"]), 1)
        quota_runs.start_run(self.state, self.cfg, cwd=str(self.work), prompt_file=str(self.prompt), task_type="implement",
                             pool="pa", now=NOW + 5 * MIN, rng=__import__("random").Random(1), root=self.adapters)
        self.assertEqual(len([s for s in self.seen if s[0] == "hosta"]), 2)


class TimedWaitGuards(tick_tests.Base):
    """Rows waiting on a clock (`TIMED_WAITS`) belong to `resume-due`; the tick and the store leave them."""

    def waiting(self):
        self.mk("e1", "waiting", wait_reason="environment", session_id="s", resume_after="2999-01-01T00:00:00Z",
                start_args={"cwd": str(self.tmp), "prompt_file": "p"})

    def test_the_store_does_not_hand_an_environment_wait_to_another_claimer(self):
        self.waiting()
        self.assertFalse(self.store().transition("e1", ["waiting"], "queued"))
        self.assertEqual(self.row("e1")["status"], "waiting")

    def test_a_message_does_not_requeue_an_environment_wait(self):
        self.waiting()
        inbox = autopilot._inbox(self.sr, "e1")
        inbox.mkdir(parents=True, exist_ok=True)
        (inbox / "m-1.msg").write_text("hello")
        out = self.tick()
        self.assertEqual((out["messages"], self.row("e1")["status"]), ([], "waiting"))

    def test_the_finished_phase_raises_nothing_for_an_environment_wait(self):
        self.waiting()
        self.tick()
        self.assertEqual(self.open_items(), [])
        self.assertNotIn("processed", self.row("e1")["start_args"].get("autopilot", {}))


class ItemHandling(tick_tests.Base):
    """PF9: the open item, not a saved id, says what was opened."""

    def setUp(self):
        super().setUp()
        self.cfg = {"preflight": {"backoff_min": [5, 20], "owner_after_min": 60}}

    def phase(self, at):
        autopilot._environment_items(self.sr, autopilot._Items(self.sr, {}, at), self.cfg, at, {})

    def ref(self, cause):
        return f"pool:codex|{cause}"

    def test_pf9_an_item_opened_by_a_crashed_tick_is_adopted_not_duplicated(self):
        env_health.report(self.sr, "pool:codex", "config", "logged_out", "check", NOW, self.cfg)
        hitl.open_item(self.sr, hitl_type="permission_admin", title="crashed before saving", gate="H6", now=NOW,
                       admission_class="hard_gate", hard_gate=True,
                       origin={"kind": "record", "record_kind": "environment", "ref": self.ref("logged_out")})
        self.phase(NOW + MIN)
        self.assertEqual(len(self.open_items("H6")), 1)

    def test_pf9_an_item_whose_record_cleared_before_it_was_saved_is_closed(self):
        hitl.open_item(self.sr, hitl_type="permission_admin", title="orphan", gate="H6", now=NOW,
                       admission_class="hard_gate", hard_gate=True,
                       origin={"kind": "record", "record_kind": "environment", "ref": self.ref("logged_out")})
        self.phase(NOW + MIN)
        self.assertEqual(self.open_items("H6"), [])

    def test_an_item_the_owner_closed_is_not_opened_again_for_the_same_failure(self):
        env_health.report(self.sr, "pool:codex", "config", "logged_out", "check", NOW, self.cfg)
        self.phase(NOW)
        hitl.close_item(self.sr, self.open_items("H6")[0]["id"], reason="answered", by="owner")
        env_health.report(self.sr, "pool:codex", "config", "logged_out", "check", NOW + 30 * MIN, self.cfg)
        self.phase(NOW + 31 * MIN)
        self.assertEqual(self.open_items("H6"), [])

    def test_a_record_of_a_pool_no_longer_configured_closes_its_item(self):
        env_health.report(self.sr, "pool:codex", "config", "logged_out", "check", NOW, self.cfg)
        self.phase(NOW)
        self.cfg = {**self.cfg, "pools": {"other": {"host": "h"}}}
        self.phase(NOW + MIN)
        self.assertEqual(self.open_items("H6"), [])
        self.assertEqual([r for r in hitl.list_ops_recovery(self.sr, status="open") if r.get("source") == "autopilot:env_health"], [])

    def test_pf8_a_crash_resume_checks_the_pool_before_it_charges_its_budget(self):
        wt = self.make_worktree(self.make_repo())
        sa = {"cwd": str(wt), "task_type": "implement", "prompt_file": "p"}
        self.mk("i", "interrupted", host="h", pool="pa", session_id="s", worktree=str(wt), branch="autopilot/x", start_args=sa)
        env_health.report(self.sr, "pool:pa", "transient", "model_not_found", "run", NOW, self.cfg)
        sched = {**self.cfg, "pools": {"pa": {"host": "h"}}}
        self.tick(now=NOW + MIN, sched_cfg=sched)
        row = self.row("i")
        self.assertEqual(row["status"], "interrupted")
        self.assertEqual(row["start_args"].get("autopilot", {}).get("crash_attempts", 0), 0)


class MessagesAndRestarts(tick_tests.Base):
    """PF15: a message that rode on a rejected resume is not lost."""

    def setUp(self):
        super().setUp()
        self.wt = self.make_worktree(self.make_repo())
        self.sched = {"preflight": {"backoff_min": [5, 20]}, "pools": {"pa": {"host": "h"}}}

    def interrupted(self, rid="i", **extra):
        sa = {"cwd": str(self.wt), "task_type": "implement", "prompt_file": "p"}
        self.mk(rid, "interrupted", host="h", pool="pa", session_id="s", worktree=str(self.wt), branch="autopilot/x",
                start_args=sa, **extra)
        env_health.report(self.sr, "pool:pa", "transient", "model_not_found", "run", NOW, self.sched)

    def inbox_messages(self, rid="i"):
        inbox = autopilot._inbox(self.sr, rid)
        return {"plain message": lambda: autopilot._write_private(inbox / "note.msg", "plain note"),
                "owner answer": lambda: autopilot._write_private(inbox / f"{autopilot.ANSWER_FILE}H-1.msg", "the owner answers")}

    def test_pf15_a_crash_resume_that_carries_a_message_is_not_held_and_has_no_pool_check(self):
        for name in self.inbox_messages():
            with self.subTest(name):
                rid = f"c-{name[:3]}"
                self.interrupted(rid)
                self.inbox_messages(rid)[name]()
                self.tick(now=NOW + MIN, sched_cfg=self.sched)
                self.assertIn(self.row(rid)["status"], ("queued", "running"))
                self.assertEqual(self.row(rid)["start_args"]["autopilot"]["crash_attempts"], 1)
                for args, _n in (x for x in self.launched if rid in x[0]):
                    self.assertEqual(args[:3], ["run", "resume", "--run-id"])
                    self.assertNotIn("--reason", args)  # only a resume without messages is checked against the pool

    def test_pf15_a_resume_without_messages_still_names_its_reason(self):
        self.interrupted()
        env_health.clear(self.sr, "pool:pa")
        self.tick(now=NOW + MIN, sched_cfg=self.sched)
        args, _ = self.launched[-1]
        self.assertEqual(args[args.index("--reason") + 1], "crash")

    def test_pf15_a_rejection_without_work_keeps_the_messages_for_the_next_launch(self):
        for name in self.inbox_messages():
            with self.subTest(name):
                rid = f"w-{name[:3]}"
                self.inbox_messages(rid)[name]()
                paths = [str(p) for p, _t in autopilot._queued_messages(self.sr, rid)]
                self.mk(f"w-{name[:3]}", "waiting", wait_reason="environment", host="h", pool="pa",
                        start_args={"autopilot": {"delivering": paths, "launcher": {"pid": 1}}})
                self.store().set_fields(rid, pid=4242)  # the agent was spawned, then the host turned it down
                autopilot._settle_messages(self.sr, self.store(), {"held_messages": []})
                ap = self.row(rid)["start_args"]["autopilot"]
                self.assertTrue(all(Path(p).exists() for p in paths))
                self.assertEqual((ap.get("delivering"), ap.get("hold_messages")), (paths, None))  # settled when the relaunch ends
                for p in paths:
                    Path(p).unlink()

    def test_pf15_a_message_stays_in_the_inbox_when_the_rejected_resume_ends_manual(self):
        for name in self.inbox_messages():
            with self.subTest(name):
                rid = f"m-{name[:3]}"
                self.inbox_messages(rid)[name]()
                paths = [str(p) for p, _t in autopilot._queued_messages(self.sr, rid)]
                self.mk(rid, "manual", host="h", pool="pa", error_code="model_not_found",
                        start_args={"autopilot": {"delivering": paths, "launcher": {"pid": 1}}})
                self.store().set_fields(rid, pid=4242)
                autopilot._settle_messages(self.sr, self.store(), {"held_messages": []})
                self.assertTrue(all(Path(p).exists() for p in paths))
                for p in paths:
                    Path(p).unlink()

    def test_a_restart_gives_its_crash_attempt_back_when_the_pool_fails_at_launch(self):
        wt = self.wt
        prompt = self.tmp / "task.md"
        prompt.write_text("original task", encoding="utf-8")
        sa = {"cwd": str(wt), "task_type": "implement", "prompt_file": str(prompt)}
        self.mk("r", "interrupted", host="h", worktree=str(wt), branch="autopilot/x", start_args=sa)
        self.tick(now=NOW)
        ap = self.row("r")["start_args"]["autopilot"]
        self.assertEqual((ap["crash_attempts"], ap.get("restart_attempt")), (1, True))


class MessageFlows(tick_tests.Base):
    """PF17: each message is delivered exactly once or held, and the host's error stays visible."""

    def messages(self, rid):
        inbox = autopilot._inbox(self.sr, rid)
        return {"plain message": ("note.msg", "plain note"),
                "owner answer": (f"{autopilot.ANSWER_FILE}H-1.msg", "the owner answers")}, inbox

    def row_with(self, rid, status, name, **fields):
        table, inbox = self.messages(rid)
        fname, text = table[name]
        path = inbox / fname
        if not path.exists():
            autopilot._write_private(path, text)
        sa = {"autopilot": {"delivering": [str(path)], "launcher": {"pid": 1}}}
        self.mk(rid, status, host="h", pool="pa", start_args=sa, **fields)
        self.store().set_fields(rid, pid=4242)  # the agent was spawned
        return path

    def settle(self):
        out = {"held_messages": [], "messages": []}
        autopilot._settle_messages(self.sr, self.store(), out)
        autopilot._messages(self.sr, self.store(), out)
        return out

    def names(self):
        return ("plain message", "owner answer")

    def test_flow_crash_accepted_delivers_once(self):
        for name in self.names():
            with self.subTest(name):
                path = self.row_with(f"a-{name[:3]}", "ready", name)
                self.settle()
                self.assertFalse(path.exists())
                self.assertEqual(self.row(f"a-{name[:3]}")["status"], "ready")

    def test_flow_crash_rejected_holds_the_message_and_shows_the_error(self):
        for name in self.names():
            with self.subTest(name):
                rid = f"r-{name[:3]}"
                path = self.row_with(rid, "manual", name, error_code="model_not_found")
                sa = self.row(rid)["start_args"]
                sa["last_result"] = {"text": "", "error": {"code": "model_not_found", "message": "rejected"}}
                self.store().set_fields(rid, start_args=sa)
                self.settle()
                row = self.row(rid)
                self.assertEqual((row["status"], row["error_code"]), ("manual", "model_not_found"))
                self.assertTrue(path.exists())

    def test_flow_restart_with_a_quota_stop_delivers_once(self):
        for name in self.names():
            with self.subTest(name):
                rid = f"q-{name[:3]}"
                path = self.row_with(rid, "waiting", name, wait_reason="quota")
                self.settle()
                self.assertFalse(path.exists())

    def test_flow_restart_rejected_then_accepted_delivers_once(self):
        for name in self.names():
            with self.subTest(name):
                rid = f"x-{name[:3]}"
                path = self.row_with(rid, "waiting", name, wait_reason="environment")
                self.settle()
                self.assertTrue(path.exists())  # the restart's prompt file carries it; the files wait for the end
                self.assertEqual(self.row(rid)["start_args"]["autopilot"].get("delivering"), [str(path)])
                self.assertEqual(self.row(rid)["status"], "waiting")  # not requeued with a second copy
                self.store().set_fields(rid, status="ready", wait_reason=None)
                self.settle()
                self.assertFalse(path.exists())  # settled once, when the relaunch ended
                self.assertEqual(self.row(rid)["status"], "ready")

    def test_flow_restart_rejected_up_to_the_cap_stays_manual_with_the_host_error(self):
        for name in self.names():
            with self.subTest(name):
                rid = f"c-{name[:3]}"
                path = self.row_with(rid, "waiting", name, wait_reason="environment")
                self.settle()
                sa = self.row(rid)["start_args"]
                sa["last_result"] = {"text": "", "error": {"code": None, "message": "rejected by the host"}}
                self.store().set_fields(rid, status="manual", wait_reason=None, error_code="environment_rejected",
                                        start_args=sa)
                self.settle()
                row = self.row(rid)
                self.assertEqual((row["status"], row["error_code"]), ("manual", "environment_rejected"))
                self.assertIn("rejected by the host", json.dumps(row["start_args"]["last_result"]))
                self.assertTrue(path.exists())
                self.assertTrue(row["start_args"]["autopilot"].get("hold_messages"))


class MinorFour(tick_tests.Base):
    def test_a_crash_resume_clears_a_stale_restart_marker(self):
        wt = self.make_worktree(self.make_repo())
        sa = {"cwd": str(wt), "task_type": "implement", "prompt_file": "p", "autopilot": {"restart_attempt": True}}
        self.mk("i", "interrupted", host="h", pool="pa", session_id="s", worktree=str(wt), branch="autopilot/x",
                start_args=sa)
        self.tick(now=NOW)
        self.assertNotIn("restart_attempt", self.row("i")["start_args"]["autopilot"])

    def test_unknown_scheduling_config_opens_no_pool_item(self):
        env_health.report(self.sr, "pool:codex", "config", "logged_out", "check", NOW, {})
        autopilot._environment_items(self.sr, autopilot._Items(self.sr, {}, NOW), None, NOW + MIN, {})
        self.assertEqual(self.open_items("H6"), [])


class AdmissionFlips(tick_tests.Base):
    """PF18: with admission closed the scheduling config is unknown; an open pool item must survive that."""

    def test_an_open_pool_item_survives_a_closed_admission_and_closes_on_recovery(self):
        import quota_runs as qruns
        pool = sorted(qruns.load_config()["pools"])[0]
        env_health.report(self.sr, f"pool:{pool}", "config", "logged_out", "check", NOW, {})
        self.tick(now=NOW + MIN, sched_cfg=None)
        opened = self.open_items("H6")
        self.assertEqual(len(opened), 1)
        self.reader.pressure = "critical"  # admission closed: the tick cannot know the pools
        out = self.tick(now=NOW + 2 * MIN, sched_cfg=None)
        self.assertFalse(out["admission"]["admit"])
        self.assertEqual([i["id"] for i in self.open_items("H6")], [opened[0]["id"]])
        self.reader.pressure = "normal"
        self.tick(now=NOW + 3 * MIN, sched_cfg=None)
        self.assertEqual([i["id"] for i in self.open_items("H6")], [opened[0]["id"]])
        env_health.clear(self.sr, f"pool:{pool}")  # the pool really recovered
        self.tick(now=NOW + 4 * MIN, sched_cfg=None)
        self.assertEqual(self.open_items("H6"), [])


class FetchGuards(FetchFailureTest):
    def test_a_health_store_error_never_fails_the_repository_work(self):
        repo = self.make_repo()
        with mock.patch.object(env_health, "blocked", side_effect=OSError("lock")), \
                mock.patch.object(env_health, "clear", side_effect=OSError("lock")):
            out = self.go(repo, NOW)
        self.assertEqual(len(self.launched), 1, out)

    def test_a_failing_report_still_skips_the_item(self):
        bad = self.make_repo(name="bad")
        subprocess.run(["git", "-C", str(bad), "remote", "set-url", "origin", str(self.tmp / "gone.git")], check=True)
        with mock.patch.object(env_health, "report", side_effect=OSError("lock")):
            out = self.go(bad, NOW + MIN)
        self.assertEqual(out["skipped"], [{"item": "i1", "reason": "fetch_failed"}])


class RepoFetch(FetchFailureTest):
    def pending(self, repos):
        return [{"id": f"b{n}", "alias": f"IN-{n}", "title": "t", "kind": "bug", "summary": "s", "repos": [r],
                 "released": [], "basis": "x"} for n, r in enumerate(repos, 1)]

    def test_pf10_a_failing_repository_does_not_stop_other_repro_work(self):
        bad, good = self.broken_repo(), self.make_repo(name="good")
        by_name = {"bad": bad, "good": good}
        out = self.tick(now=NOW, intake_ready=lambda: [], intake_start=self.start_hook,
                        resolve_repo=lambda n: by_name[n], intake_repro_pending=lambda: self.pending(["bad", "good"]),
                        intake_repro=lambda *a: {})
        self.assertEqual(len(self.launched), 1)
        self.assertIn({"item": "b1", "reason": "fetch_failed"}, out["skipped"])
        attempts = json.loads((self.sr / "autopilot" / "repro-attempts.json").read_text())
        self.assertNotIn("b1", attempts)
        self.assertIn("b2", attempts)

    def test_pf11_unrelated_fetch_configuration_cannot_fail_the_base_fetch(self):
        repo = self.make_repo()
        subprocess.run(["git", "-C", str(repo), "config", "--add", "remote.origin.fetch",
                        "+refs/heads/gone:refs/remotes/origin/gone"], check=True)
        self.assertEqual(len(autopilot._remote_base(repo)), 40)

    def test_pf11_a_real_failure_still_blocks(self):
        with self.assertRaises(autopilot.AutopilotError):
            autopilot._remote_base(self.broken_repo())


class RoundThree(PreflightBase):
    """Re-review of 35e3b95: PF12, PF8 (crash resumes), PF13 and the minor items."""

    def mk_claimed(self, run_id="run-c", reason_attempts=1, **fields):
        self.store().create_run(
            run_id, kind="background", status="running", task_type="implement", host="hosta", pool="pa", model="m-a",
            start_args={"autopilot": {"nonce": "n1", "crash_attempts": reason_attempts}, "cwd": str(self.work),
                        "prompt_file": str(self.prompt), "task_type": "implement", "pool": "pa", "host": "hosta",
                        "model": "m-a"}, **fields)
        self.store().record_session(run_id, session_id="sess-9")
        return run_id

    def resume_with(self, rid, reason, result):
        pfile = self.tmp / f"{reason}.md"
        pfile.write_text("carry on")
        with mock.patch.object(quota_runs, "_execute", return_value=result):
            return quota_runs.resume_run(self.state, self.cfg, rid, str(pfile), nonce="n1", reason=reason, now=NOW,
                                         rng=random.Random(1), root=self.adapters)

    def error_text(self, rid):
        return json.dumps(self.store().get_run(rid)["start_args"].get("last_result"))

    def test_pf12_a_resumed_session_that_keeps_being_rejected_goes_manual_with_the_host_error(self):
        rid = self.stop_for_quota()["run"]["run_id"]
        before = self.store().get_run(rid)["model"]
        self.cfg["pools"]["pa"]["model"] = "m-new"  # the session keeps its old model; it is never switched silently
        at = NOW + 3 * datetime.timedelta(hours=1)
        for _ in range(8):
            row = self.store().get_run(rid)
            if row["status"] != "waiting":
                break
            env_health.clear(self.state, "pool:pa")  # successes on the new model keep clearing the record
            with mock.patch.object(quota_runs, "_execute", return_value=rejected(session_id="sess-1")):
                self.resume(at)
            at += datetime.timedelta(hours=1)
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["error_code"], row["session_id"]), ("manual", "environment_rejected", "sess-1"))
        self.assertEqual(row["model"], before)
        self.assertIn("rejected", self.error_text(rid))

    def test_a_launch_that_worked_resets_the_row_counters(self):
        row = self.row(self.start(pool="pa", dry_run=False))
        rid = row["run_id"]
        self.store().set_fields(rid, start_args={**row["start_args"], "env_rejected": 2, "env_uncoded": 2})
        self.set_plan([{"out": {"text": "done", "session_id": "s"}}])
        self.store().transition(rid, [row["status"]], "waiting", wait_reason="environment",
                                resume_after=qr.iso(NOW), host=None, pool=None, model=None, session_id=None)
        self.resume(NOW + MIN)
        sa = self.store().get_run(rid)["start_args"]
        self.assertEqual((sa.get("env_rejected"), sa.get("env_uncoded")), (None, None))

    def test_pf8_a_rejected_crash_resume_waits_gives_the_attempt_back_and_leaves_a_record(self):
        rid = self.mk_claimed()
        out = self.resume_with(rid, "crash", rejected(session_id="sess-9"))
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["wait_reason"], row["session_id"]), ("waiting", "environment", "sess-9"))
        self.assertEqual(row["start_args"]["autopilot"]["crash_attempts"], 0)
        self.assertEqual(env_health.entries(self.state)["pool:pa"]["cause"], "model_not_found")

    def test_pf8_a_crash_resume_into_a_blocked_pool_is_not_run_and_gives_the_attempt_back(self):
        rid = self.mk_claimed()
        env_health.report(self.state, "pool:pa", "transient", "model_not_found", "run", NOW, self.cfg, model="m-a")
        self.resume_with(rid, "crash", RunnerResult("must not run", session_id="sess-9"))
        self.assertEqual(self.calls(), [])
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["start_args"]["autopilot"]["crash_attempts"]), ("waiting", 0))

    def test_pf8_an_owners_answer_is_delivered_whatever_the_record_says(self):
        rid = self.mk_claimed()
        env_health.report(self.state, "pool:pa", "transient", "model_not_found", "run", NOW, self.cfg, model="m-a")
        self.resume_with(rid, "answer", RunnerResult("thanks", session_id="sess-9"))
        self.assertEqual(self.store().get_run(rid)["status"], "ready")

    def test_pf13_the_host_error_reaches_the_owner_on_every_new_path_to_manual(self):
        self.cfg["auto_continue"]["enabled"] = False
        with mock.patch.object(quota_runs, "_execute", return_value=rejected()):
            self.assertIn("rejected", self.error_text(self.row(self.start(pool="pa"))["run_id"]))
        self.cfg["auto_continue"]["enabled"] = True
        uncoded = RunnerResult("", status="failed", is_error=True, exit_code=1, error_message="no subscription",
                               cost_usd=0.0)
        with mock.patch.object(quota_runs, "_execute", return_value=uncoded):
            rid = self.row(self.start(pool="pa"))["run_id"]
            at = NOW
            for _ in range(5):
                row = self.store().get_run(rid)
                if row["status"] != "waiting":
                    break
                at = datetime.datetime.strptime(row["resume_after"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
                self.resume(at)
        self.assertEqual(self.store().get_run(rid)["error_code"], "environment_attempts")
        self.assertIn("no subscription", self.error_text(rid))

    def test_a_health_store_error_never_fails_a_launch_or_hides_its_result(self):
        boom = mock.patch.object(env_health, "clear", side_effect=OSError("lock timeout"))
        with boom, mock.patch.object(env_health, "check_passed", side_effect=OSError("lock timeout")):
            self.set_plan([{"out": {"text": "all done", "session_id": "s"}}])
            row = self.row(self.start(pool="pa"))
        self.assertEqual(row["status"], "ready")
        with mock.patch.object(env_health, "report", side_effect=OSError("lock timeout")), \
                mock.patch.object(quota_runs, "_execute", return_value=rejected()):
            row = self.row(self.start(pool="pa"))
        self.assertEqual(row["status"], "waiting")

    def test_a_check_that_passes_leaves_the_result_recorded_when_the_store_fails_afterwards(self):
        with mock.patch.object(env_health, "entries", side_effect=OSError("unreadable")):
            self.set_plan([{"out": {"text": "all done", "session_id": "s"}}])
            row = self.row(self.start(pool="pa"))
        self.assertEqual(row["status"], "ready")

    def test_a_restart_launch_into_a_failing_pool_gives_the_crash_attempt_back(self):
        rid = self.mk_claimed()
        row = self.store().get_run(rid)
        self.assertEqual(row["start_args"]["autopilot"]["crash_attempts"], 1)  # the tick charged it
        sa = dict(row["start_args"])
        sa["autopilot"] = {**sa["autopilot"], "restart_attempt": True}
        self.store().set_fields(rid, start_args=sa, session_id=None)
        self.checks["hosta"] = NET_FAIL
        self.start(run_id=rid, nonce="n1", pool="pa")
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["start_args"]["autopilot"]["crash_attempts"]), ("waiting", 0))


    def test_a_restart_launch_into_a_failing_pool_gives_the_crash_attempt_back(self):
        rid = self.mk_claimed()
        row = self.store().get_run(rid)
        sa = dict(row["start_args"])
        sa["autopilot"] = {**sa["autopilot"], "restart_attempt": True}
        self.store().set_fields(rid, start_args=sa, session_id=None)
        self.checks["hosta"] = NET_FAIL
        self.start(run_id=rid, nonce="n1", pool="pa")
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["start_args"]["autopilot"]["crash_attempts"]), ("waiting", 0))


class LastedAndDisabled(tick_tests.Base):
    def phase(self, cfg, at):
        autopilot._environment_items(self.sr, autopilot._Items(self.sr, {}, at), cfg, at, {})

    def test_one_rejection_followed_by_an_idle_hour_opens_nothing(self):
        cfg = {"preflight": {"backoff_min": [5, 20], "owner_after_min": 60}}
        env_health.report(self.sr, "pool:codex", "transient", "model_not_found", "run", NOW, cfg)
        self.phase(cfg, NOW + 3 * 60 * MIN)
        self.assertEqual([r for r in hitl.list_ops_recovery(self.sr, status="open") if r.get("source") == "autopilot:env_health"], [])
        env_health.report(self.sr, "pool:codex", "transient", "model_not_found", "run", NOW + 70 * MIN, cfg)
        self.phase(cfg, NOW + 71 * MIN)
        self.assertEqual(len([r for r in hitl.list_ops_recovery(self.sr, status="open") if r.get("source") == "autopilot:env_health"]), 1)

    def test_pf16_disabled_preflight_still_tells_the_owner_about_a_failing_fetch(self):
        env_health.report(self.sr, "pool:codex", "config", "logged_out", "check", NOW, {})
        env_health.report(self.sr, "fetch:/r/app", "transient", "fetch_failed", "check", NOW, {})
        env_health.report(self.sr, "fetch:/r/app", "transient", "fetch_failed", "check", NOW + 70 * MIN, {})
        self.phase({"preflight": {"enabled": False, "owner_after_min": 60}}, NOW + 71 * MIN)
        titles = [r["title"] for r in hitl.list_ops_recovery(self.sr, status="open") if r.get("source") == "autopilot:env_health"]
        self.assertEqual(len(titles), 1)
        self.assertIn("app", titles[0])

    def test_disabled_preflight_opens_no_items_from_leftover_records(self):
        env_health.report(self.sr, "pool:codex", "config", "logged_out", "check", NOW, {})
        self.phase({"preflight": {"enabled": False}}, NOW + MIN)
        self.assertEqual(self.open_items("H6"), [])


class BaseChoice(FetchFailureTest):
    """PF14: main's choice of base, one branch fetched, within the old 120 seconds."""

    def remote_with(self, repo, **branches):
        bare = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "trunk", str(bare)], check=True)
        work = self.tmp / "w"
        subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
        env = ["-c", "user.email=a@b", "-c", "user.name=a"]
        shas = {}
        for name in branches:
            subprocess.run(["git", "-C", str(work), *env, "checkout", "-q", "-B", name], check=True)
            subprocess.run(["git", "-C", str(work), *env, "commit", "-q", "--allow-empty", "-m", name], check=True)
            subprocess.run(["git", "-C", str(work), "push", "-q", str(bare), name], check=True)
            shas[name] = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], capture_output=True,
                                        text=True, check=True).stdout.strip()
        subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin", str(bare)], check=True)
        return shas

    def test_pf14_the_branch_of_the_local_origin_head_comes_first(self):
        repo = self.make_repo()
        shas = self.remote_with(repo, main=1, dev=1)
        subprocess.run(["git", "-C", str(repo), "fetch", "-q", "origin"], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "set-head", "origin", "dev"], check=True)
        self.assertEqual(autopilot._remote_base(repo), shas["dev"])

    def test_pf14_a_deleted_branch_of_the_local_origin_head_falls_back_to_the_remote_default(self):
        repo = self.make_repo()
        shas = self.remote_with(repo, trunk=1, dev=1)
        subprocess.run(["git", "-C", str(repo), "fetch", "-q", "origin"], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "set-head", "origin", "dev"], check=True)
        subprocess.run(["git", "-C", str(self.tmp / "remote.git"), "branch", "-q", "-D", "dev"], check=True)
        self.assertEqual(autopilot._remote_base(repo), shas["trunk"])

    def test_pf14_an_unreachable_remote_is_still_fetch_failed_with_a_local_origin_head(self):
        repo = self.make_repo()
        self.remote_with(repo, trunk=1, dev=1)
        subprocess.run(["git", "-C", str(repo), "fetch", "-q", "origin"], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "set-head", "origin", "dev"], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin", str(self.tmp / "gone.git")], check=True)
        with self.assertRaises(autopilot.AutopilotError) as caught:
            autopilot._remote_base(repo)
        self.assertEqual(caught.exception.code, "fetch_failed")

    def test_pf14_a_remote_with_an_unborn_head_and_one_branch_works_as_before(self):
        repo = self.make_repo()
        shas = self.remote_with(repo, main=1)  # the bare repository's HEAD names the unborn branch `trunk`
        subprocess.run(["git", "-C", str(repo), "remote", "set-head", "origin", "-d"], check=False)
        self.assertEqual(autopilot._remote_base(repo), shas["main"])

    def test_pf14_the_two_network_calls_share_the_old_120_seconds(self):
        repo = self.make_repo()
        self.remote_with(repo, main=1)
        subprocess.run(["git", "-C", str(repo), "remote", "set-head", "origin", "-d"], check=False)
        timeouts, real = {}, autopilot._git

        def spy(repo_, *args, **kw):
            timeouts[args[0]] = kw.get("timeout")
            return real(repo_, *args, **kw)

        clock = iter([0, 0, 100, 100, 100])

        class Clock:  # only the module `autopilot` sees it, not subprocess
            monotonic = staticmethod(lambda: next(clock))
            __getattr__ = staticmethod(lambda name: getattr(time, name))

        with mock.patch.object(autopilot, "_git", side_effect=spy), mock.patch.object(autopilot, "time", Clock):
            autopilot._remote_base(repo)
        self.assertEqual((timeouts["ls-remote"], timeouts["fetch"]), (120, 20))  # 100 seconds went to the first call


if __name__ == "__main__":
    unittest.main()
