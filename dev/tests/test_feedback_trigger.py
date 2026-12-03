"""Feedback completion trigger: `feedback reconcile --notify`, `feedback notify` and the stop hook.

CLI runs go through subprocess in a fake HOME with a temporary repo and state root; the HITL `local`
outlet is the default, and the one delivery test uses a stub outlet under a temporary loome root, so
nothing real is ever sent. The hook is tested in-process with an injected spawn, plus once as a real
subprocess for speed and for the detached run.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_testing import TestsTestCase, write_json  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / "core" / "hooks" / "feedback_trigger.py"
sys.path.insert(0, str(REPO / "core" / "hooks"))
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import config as cfg_mod  # noqa: E402
import delivery as delivery_mod  # noqa: E402
import feedback_trigger as trigger  # noqa: E402
from core.handoff import hitl  # noqa: E402

STUB_OUTLET = '''
import json, os
def send(item, ctx):
    with open(os.environ["STUB_LOG"], "a") as fh:
        fh.write(json.dumps({"id": item["id"], "title": item["title"], "body": item["body"]}) + "\\n")
    return {"ok": True}
def target(item, ctx):
    return {"adapter": "im", "target_kind": "dm", "target": "u-alice"}
'''


class FeedbackBase(TestsTestCase):
    def setUp(self):
        super().setUp()
        self.state_root = self.tmp / "state-root"
        self.state_root.mkdir()
        self.env["LOOME_STATE_ROOT"] = str(self.state_root)
        self.config_path = self.repo / ".loome" / "config" / "project.json"

    def set_pipeline(self, pipe: dict, **delivery) -> None:
        conf = json.loads(self.config_path.read_text(encoding="utf-8"))
        conf["delivery"]["pipeline"] = pipe
        conf["delivery"].update(delivery)
        write_json(self.config_path, conf)

    def add_finding(self, fid: str, summary: str) -> None:
        d = self.state_root / "requirements" / "IT-1"
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "review.findings.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"id": fid, "location": f"src/{fid}.py:10", "level": "must-fix",
                                 "fixed_here": False, "reusable": True, "repo": "app",
                                 "summary": summary}) + "\n")

    def notices(self):
        return [i for i in hitl.list_items(self.state_root, status=None)
                if (i.get("origin") or {}).get("kind") == "notice"
                and (i.get("origin") or {}).get("record_kind") == "feedback"]

    def notified_doc(self):
        return json.loads((self.state_root / "feedback" / "last-notified.json").read_text(encoding="utf-8"))


class NotifyTests(FeedbackBase):
    def test_notice_once_for_new_items_and_none_on_repeat(self):
        self.set_pipeline({"preset": "standard@1"})
        self.add_finding("CR-1", "Missing timeout on HTTP call")
        first = self.ok("feedback", "reconcile", "--notify")
        self.assertEqual(first["notify"]["notified"], 1)
        notes = self.notices()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["status"], "closed")
        self.assertIn("derive_checks_from_findings: 1", notes[0]["body"])
        self.assertIn("reconciling-feedback", notes[0]["body"])
        path = self.state_root / "feedback" / "last-notified.json"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        again = self.ok("feedback", "reconcile", "--notify")
        self.assertEqual((again["notify"]["notified"], again["notify"]["reason"]), (0, "no_new_items"))
        self.assertEqual(len(self.notices()), 1)
        # A new finding notifies again, and only for itself.
        self.add_finding("CR-2", "Unbounded retry loop")
        third = self.ok("feedback", "reconcile", "--notify")
        self.assertEqual(third["notify"]["notified"], 1)
        self.assertEqual(len(self.notices()), 2)
        self.assertEqual(len(self.notified_doc()["projects"][str(self.repo.resolve())]["keys"]), 2)

    def test_no_notice_without_the_flag(self):
        self.set_pipeline({"preset": "standard@1"})
        self.add_finding("CR-1", "Missing timeout on HTTP call")
        self.assertNotIn("notify", self.ok("feedback", "reconcile"))
        self.assertEqual(self.notices(), [])
        self.assertFalse((self.state_root / "feedback" / "last-notified.json").exists())

    def test_stages_off_notify_nothing_and_write_nothing(self):
        self.set_pipeline({"preset": "minimal@1"})
        self.add_finding("CR-1", "Missing timeout on HTTP call")
        out = self.ok("feedback", "reconcile", "--notify")
        self.assertEqual(out["notify"]["reason"], "no_enabled_stages")
        self.assertEqual(self.notices(), [])
        self.assertFalse((self.state_root / "feedback" / "last-notified.json").exists())

    def test_observe_only_stages_notify_nothing(self):
        self.set_pipeline({"preset": "standard@1", "stages": {"checks": {"mode": "observe"},
                                                               "review_selection": {"mode": "off"},
                                                               "report": {"mode": "off"}}})
        self.add_finding("CR-1", "Missing timeout on HTTP call")
        out = self.ok("feedback", "reconcile", "--notify")
        self.assertEqual(out["next_actions"], [])
        self.assertEqual(self.notices(), [])

    def test_notified_set_shrinks_when_items_clear(self):
        self.set_pipeline({"preset": "standard@1"})
        self.add_finding("CR-1", "Missing timeout on HTTP call")
        self.ok("feedback", "reconcile", "--notify")
        (self.state_root / "requirements" / "IT-1" / "review.findings.jsonl").unlink()
        self.ok("feedback", "reconcile", "--notify")
        self.assertEqual(self.notified_doc()["projects"][str(self.repo.resolve())]["keys"], [])
        self.add_finding("CR-1", "Missing timeout on HTTP call")
        self.assertEqual(self.ok("feedback", "reconcile", "--notify")["notify"]["notified"], 1)

    def test_symlinked_feedback_dir_is_refused(self):
        self.set_pipeline({"preset": "standard@1"})
        self.add_finding("CR-1", "Missing timeout on HTTP call")
        real = self.tmp / "elsewhere"
        real.mkdir()
        (self.state_root / "feedback").symlink_to(real)
        rc, env = self.run_cli("feedback", "reconcile", "--notify")
        self.assertNotEqual(rc, 0, env)
        self.assertEqual(list(real.iterdir()), [])

    def test_notify_body_file_opens_one_notice(self):
        body = self.tmp / "digest.md"
        body.write_text("Daily digest\n- 2 drafts to review\ncontact bob@example.com\n", encoding="utf-8")
        out = self.ok("feedback", "notify", "--body-file", str(body), "--title", "Digest")
        self.assertTrue(out["notice"].startswith("H-"))
        notes = self.notices()
        self.assertEqual(len(notes), 1)
        self.assertEqual((notes[0]["title"], notes[0]["status"]), ("Digest", "closed"))
        self.assertIn("2 drafts to review", notes[0]["body"])
        self.assertNotIn("bob@example.com", notes[0]["body"])  # G1 redaction

    def test_notify_body_file_rejects_missing_empty_and_symlink(self):
        empty = self.tmp / "empty.md"
        empty.write_text("  \n", encoding="utf-8")
        link = self.tmp / "link.md"
        link.symlink_to(empty)
        for p in (self.tmp / "nope.md", empty, link):
            rc, env = self.run_cli("feedback", "notify", "--body-file", str(p))
            self.assertEqual((rc, env["error"]["code"]), (2, "usage"), env)
        self.assertEqual(self.notices(), [])

    def test_notice_goes_through_the_configured_outlet_once(self):
        root = self.tmp / "loome"
        d = root / "adapters" / "stubchat" / "handoff"
        d.mkdir(parents=True)
        (d / "outlet.py").write_text(STUB_OUTLET, encoding="utf-8")
        write_json(self.state_root / "config" / "autopilot.json", {"outlets": ["stubchat"]})
        write_json(self.state_root / "identities.json",
                   {"alice": {"display_name": "Alice", "channels": {"im": {"actor_id": "u-alice"}}}})
        self.set_pipeline({"preset": "standard@1"}, roles={"owner": "alice"}, hitl={"default_adapter": "im"},
                          handoff={"allowed_targets": {"adapters": ["im"], "users": ["u-alice"]}})
        self.add_finding("CR-1", "Missing timeout on HTTP call")
        log = self.tmp / "stub.log"
        with mock.patch.dict(os.environ, {**self.env, "STUB_LOG": str(log)}, clear=False):
            conf = cfg_mod.load(str(self.config_path))
            result = {"enabled_stages": {"checks": "suggest"}, "next_actions": [
                {"action": "derive_checks_from_findings", "stage": "checks", "count": 1,
                 "items": [{"id": "CR-1", "fingerprint": "abcd1234", "summary": "Missing timeout"}]}]}
            first = delivery_mod.feedback_notify_new(conf, self.state_root, result, loome_root=root)
            second = delivery_mod.feedback_notify_new(conf, self.state_root, result, loome_root=root)
        sent = [json.loads(x) for x in log.read_text().splitlines() if x]
        self.assertEqual(first["notified"], 1)
        self.assertEqual(second["notified"], 0)
        self.assertEqual(len(sent), 1)
        self.assertIn("derive_checks_from_findings: 1", sent[0]["body"])


class PipelineTriggerConfigTests(FeedbackBase):
    def status(self):
        return self.ok("pipeline", "status")

    def test_default_and_override_and_validation(self):
        self.set_pipeline({"preset": "standard@1"})
        self.assertEqual(self.status()["trigger"]["min_interval_minutes"], 30)
        self.set_pipeline({"preset": "standard@1", "trigger": {"min_interval_minutes": 5}})
        self.assertEqual(self.status()["trigger"]["min_interval_minutes"], 5)
        for bad in ({"min_interval_minutes": 0}, {"min_interval_minutes": True}, {"x": 1}, "soon"):
            self.set_pipeline({"preset": "standard@1", "trigger": bad})
            self.assertTrue(self.status()["errors"], bad)


class HookBase(FeedbackBase):
    def setUp(self):
        super().setUp()
        self.user_root = self.home / ".loome"
        self.core = REPO / "core"
        self.calls = []
        self.set_pipeline({"preset": "standard@1"})
        self.consent(True)
        patcher = mock.patch.dict(os.environ, {"LOOME_STATE_ROOT": str(self.state_root), "HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def consent(self, on: bool, env: str | None = None) -> None:
        doc = {"delivery": {"pipeline": {"sessions": on}}}
        if env:
            doc["env"] = env
        write_json(self.user_root / "local" / "environment.json", doc)

    def fake_spawn(self, config, state_root, fd):
        self.calls.append((config, state_root))

    def fire(self, now=1_000_000.0, cwd=None, **extra):
        return trigger.handle({"cwd": str(cwd or self.repo), **extra}, core=self.core, user_root=self.user_root,
                              spawn=self.fake_spawn, now=now)


class HookDecisionTests(HookBase):
    def test_starts_once_and_debounces_by_interval(self):
        self.assertEqual(self.fire(now=1_000_000), "started")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0], self.config_path)
        self.assertEqual(self.fire(now=1_000_000 + 29 * 60), "recent")
        self.assertEqual(self.fire(now=1_000_000 + 31 * 60), "started")
        self.assertEqual(len(self.calls), 2)

    def test_interval_comes_from_project_config(self):
        self.set_pipeline({"preset": "standard@1", "trigger": {"min_interval_minutes": 5}})
        self.assertEqual(self.fire(now=1_000_000), "started")
        self.assertEqual(self.fire(now=1_000_000 + 4 * 60), "recent")
        self.assertEqual(self.fire(now=1_000_000 + 6 * 60), "started")

    def test_held_lock_means_a_run_is_in_progress(self):
        plan = trigger.decide(str(self.repo), core=self.core, user_root=self.user_root)
        import fcntl
        import hashlib
        tag = hashlib.sha256(plan["project"].encode()).hexdigest()[:16]
        fdir = self.state_root / "feedback"
        fdir.mkdir(exist_ok=True)
        fd = os.open(str(fdir / f"trigger-{tag}.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertEqual(self.fire(), "running")
        self.assertEqual(self.calls, [])
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertEqual(self.fire(), "started")

    def test_skips_silently_when_not_wanted(self):
        self.consent(False)
        self.assertEqual(self.fire(), "skipped")
        self.consent(True, env="bot")
        self.assertEqual(self.fire(), "skipped")
        self.consent(True, env="cloud")
        self.assertEqual(self.fire(), "skipped")
        self.consent(True)
        self.set_pipeline({"preset": "minimal@1"})
        self.assertEqual(self.fire(), "skipped")
        self.set_pipeline({"preset": "standard@1", "stages": {"checks": {"mode": "observe"},
                                                               "review_selection": {"mode": "off"},
                                                               "report": {"mode": "off"}}})
        self.assertEqual(self.fire(), "skipped")
        self.set_pipeline({"preset": "standard@1"})
        self.assertEqual(self.fire(stop_hook_active=True), "skipped")
        outside = self.tmp / "no-project"
        outside.mkdir()
        self.assertEqual(self.fire(cwd=outside), "skipped")
        self.assertEqual(self.calls, [])
        self.assertFalse(list((self.state_root / "feedback").glob("trigger-*")))

    def test_symlinked_stamp_is_refused(self):
        plan = trigger.decide(str(self.repo), core=self.core, user_root=self.user_root)
        import hashlib
        tag = hashlib.sha256(plan["project"].encode()).hexdigest()[:16]
        fdir = self.state_root / "feedback"
        fdir.mkdir(mode=0o700, exist_ok=True)
        (fdir / f"trigger-{tag}.json").symlink_to(self.tmp / "target.json")
        self.assertEqual(self.fire(), "unsafe")
        self.assertEqual(self.calls, [])


class HookProcessTests(HookBase):
    def run_hook(self, payload, stdin=None):
        env = {**self.env, "LOOME_STATE_ROOT": str(self.state_root)}
        t0 = time.monotonic()
        proc = subprocess.run([sys.executable, "-B", str(HOOK)], input=stdin if stdin is not None else json.dumps(payload),
                              env=env, capture_output=True, text=True, cwd=self.repo)
        return proc, time.monotonic() - t0

    def test_returns_fast_prints_nothing_and_never_fails(self):
        for stdin in ("", "not json", "[]", "null"):
            proc, _ = self.run_hook({}, stdin=stdin)
            self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""), stdin)

    def test_real_spawn_is_detached_and_reconcile_completes(self):
        proc, elapsed = self.run_hook({"cwd": str(self.repo)})
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))
        self.assertLess(elapsed, 3.0)  # generous for loaded CI; the work itself runs detached
        rec = self.state_root / "feedback" / "last-reconcile.json"
        deadline = time.time() + 60
        while time.time() < deadline and not rec.is_file():
            time.sleep(0.2)
        self.assertTrue(rec.is_file(), "background reconcile did not finish")
        # An immediate second stop is debounced: no second stamp change.
        stamps = sorted((self.state_root / "feedback").glob("trigger-*.json"))
        self.assertEqual(len(stamps), 1)
        before = stamps[0].read_text()
        self.run_hook({"cwd": str(self.repo)})
        self.assertEqual(stamps[0].read_text(), before)


class HookRegistrationTests(unittest.TestCase):
    def test_registered_once_on_the_common_stop_event(self):
        doc = json.loads((REPO / "core" / "hooks" / "pointers.json").read_text(encoding="utf-8"))
        hits = [p for p in doc["pointers"] if p.get("id") == "feedback-trigger"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["event"], "stop")
        self.assertIn("feedback_trigger.py", hits[0]["command"])
        self.assertIn("exit 0", hits[0]["command"])

    def test_skill_documents_the_notify_commands_and_the_completion_trigger(self):
        skill = (REPO / "core" / "skills" / "reconciling-feedback" / "SKILL.md").read_text(encoding="utf-8")
        for needle in ("| RN-1 |", "| RN-2 |", "feedback notify --body-file", "feedback reconcile --notify",
                       "feedback-trigger", "min_interval_minutes"):
            self.assertIn(needle, skill)


if __name__ == "__main__":
    unittest.main()
