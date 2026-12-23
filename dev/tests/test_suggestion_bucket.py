"""Tests for PR 1: low-priority auto-archiving suggestion bucket (`D-2826fa90`).

Covers model defaults, work_item isolation/guards/promotion/archiving,
autopilot_config validation, and autopilot.tick() TTL sweep.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "core" / "store"))
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))

import autopilot  # noqa: E402
import delivery as delivery_mod  # noqa: E402
import model  # noqa: E402
import work_items  # noqa: E402
from core.workflow import autopilot_config  # noqa: E402
from data import Data  # noqa: E402
from dev.tests.test_delivery import DATA_CLI, DeliveryTestCase, write_json  # noqa: E402


class SuggestionModelAndSyncTests(DeliveryTestCase):
    def test_model_bucket_and_private_visibility_default(self):
        self.assertIn("suggestion", model.WORK_ITEM_BUCKETS)
        sug = model.validate("work_item", {"title": "Tidy helper", "status": "ready", "bucket": "suggestion"})
        self.assertEqual(sug["visibility"], "private")
        self.assertEqual(sug["bucket"], "suggestion")

    def test_suggestions_sync_in_user_export_not_project_export(self):
        self.data_cli("init")
        sug_rec = self.data_cli(
            "add", "work_item", "--title", "Optional refactor", "--project", "demo",
            "--data", json.dumps({
                "status": "intake", "bucket": "suggestion",
                "visibility": "private", "priority": "P3", "type": "improvement",
            }),
        )["record"]
        tel_rec = self.data_cli(
            "add", "work_item", "--title", "Telemetry noise", "--project", "demo",
            "--data", json.dumps({
                "status": "intake", "bucket": "telemetry",
                "visibility": "private", "source": "telemetry",
            }),
        )["record"]

        user_exp = subprocess.run(
            [sys.executable, "-B", DATA_CLI, "export", "--user", "--stable"],
            cwd=self.repo, env=self.env, capture_output=True, text=True, check=True,
        ).stdout
        proj_exp = subprocess.run(
            [sys.executable, "-B", DATA_CLI, "export", "--project", "demo", "--stable"],
            cwd=self.repo, env=self.env, capture_output=True, text=True, check=True,
        ).stdout
        self.assertIn(sug_rec["id"], user_exp)
        self.assertNotIn(tel_rec["id"], user_exp)
        self.assertNotIn(sug_rec["id"], proj_exp)


class SuggestionBucketWorkflowTests(DeliveryTestCase):
    def setUp(self):
        super().setUp()
        # Add an aggressive catch-all rule that would auto-accept/auto-start normal work items.
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", {
            "schema_version": 1,
            "owner": "alice",
            "default_priority": "P2",
            "rules": [
                {"id": "auto-all-owner", "when": {"requester": ["$owner"]},
                 "then": {"priority": "P0", "auto_start": True}},
            ],
        })

    def _q(self) -> work_items.WorkItems:
        rules = work_items.load_rules(self.repo / "project" / "delivery" / "intake-rules.json")
        return work_items.WorkItems(Data(self.env["LOOME_DATA_DB"]), "demo", rules)

    def test_add_defaults_and_rules_never_auto_accept_or_auto_start(self):
        sug = self.add(
            "sug-1", "Extract shared formatter", "manual",
            "--bucket", "suggestion", "--requester", "alice",
        )
        self.assertEqual(sug["bucket"], "suggestion")
        self.assertEqual(sug["status"], "intake")
        self.assertEqual(sug["type"], "improvement")
        self.assertEqual(sug["visibility"], "private")
        self.assertIsNone(sug["rule"])

        shown = self.ok("work-item", "show", sug["alias"])
        self.assertEqual(shown["priority"], "P3")
        self.assertFalse(shown["auto_start"])
        self.assertNotIn("rule_match", shown)

        # Even if a suggestion is a bug and rules match owner, apply-rules leaves it untouched.
        sug_bug = self.add(
            "sug-bug", "Minor warning log", "manual",
            "--bucket", "suggestion", "--type", "bug", "--requester", "alice",
        )
        self.assertEqual(self.ok("work-item", "apply-rules"), [])
        self.assertEqual(self.ok("work-item", "show", sug_bug["alias"])["status"], "intake")

        # Explicit shared visibility, non-intake ready status, or auto_start=True on add is refused.
        self.fails("work-item", "add", "--source", "manual", "--ref", "sug-shared",
                   "--title", "Bad shared", "--bucket", "suggestion", "--visibility", "shared", error="usage")
        self.fails("work-item", "add", "--source", "manual", "--ref", "sug-ready",
                   "--title", "Bad ready", "--bucket", "suggestion", "--status", "ready", error="usage")
        q = self._q()
        with self.assertRaises(work_items.WorkItemError) as ctx:
            q.add(SimpleNamespace(
                source="manual", ref="sug-auto", title="Bad auto", summary="",
                requester="alice", assignee=None, type=None, kind=None, parent=None,
                visibility=None, status=None, repo=[], priority=None, link=[],
                received_at=None, due=None, trigger=None, derived_from=[], depends_on=[],
                blocks_release=[], warns_release=[], pre_release=[], pre_release_mode=None,
                subject_version=None, bucket="suggestion", channel_origin=None,
                callback=[], input_id=None, by="agent", auto_start=True,
            ))
        self.assertEqual(ctx.exception.code, "usage")

    def test_collect_suggestion_defaults_type_to_improvement(self):
        fake_root = self.tmp / "fake-loome"
        intake_dir = fake_root / "adapters" / "stub" / "intake"
        intake_dir.mkdir(parents=True)
        write_json(intake_dir / "channel.json", {"source": "manual", "collector": "collect.py"})
        (intake_dir / "collect.py").write_text(
            "def collect(owner):\n"
            "    return {'items': [{'ref': 'col-sug-1', 'title': 'Collected suggestion', 'bucket': 'suggestion'}]}\n",
            encoding="utf-8",
        )
        q = self._q()
        res = q.collect(loome_root=fake_root)
        self.assertEqual(res["added"], 1)
        item, _ = q.load(res["items"][0]["id"])
        self.assertEqual(item["bucket"], "suggestion")
        self.assertEqual(item["type"], "improvement")
        self.assertEqual(item["priority"], "P3")
        self.assertEqual(item["visibility"], "private")
        self.assertIs(item["auto_start"], False)

    def test_guards_on_edit_decide_start_and_complete_while_in_suggestion_bucket(self):
        sug = self.add("sug-guard", "Simplify config helper", "manual", "--bucket", "suggestion", "--requester", "alice")

        # edit has no --auto-start and preserves auto_start=False across edits and --review.
        self.ok("work-item", "edit", sug["alias"], "--title", "New title", "--review", "--by", "alice")
        self.assertFalse(self.ok("work-item", "show", sug["alias"])["auto_start"])

        # decide --decision defer --auto-start is refused in suggestion bucket.
        self.fails("work-item", "decide", sug["alias"], "--decision", "defer",
                   "--reason", "not now", "--auto-start", "--by", "alice", error="usage")
        shown = self.ok("work-item", "show", sug["alias"])
        self.assertEqual(shown["bucket"], "suggestion")
        self.assertFalse(shown["auto_start"])

        # Even if a suggestion row is forged directly in the DB as ready + auto_start=True,
        # next(), start(), and complete() MUST all reject/ignore it!
        db = Data(self.env["LOOME_DATA_DB"])
        forged = db.add("work_item", {
            "title": "Forged ready suggestion", "project": "demo", "source": "manual",
            "ref": "sug-forged", "bucket": "suggestion", "status": "ready",
            "visibility": "private", "priority": "P0", "auto_start": True,
            "history": [], "repos": [], "links": [],
        })["record"]

        self.assertIsNone(self.ok("work-item", "next"))
        self.fails("work-item", "start", forged["alias"], "--by", "alice", error="state")
        self.fails("work-item", "complete", forged["alias"], "--by", "alice", "--result", "done", error="state")

    def test_isolation_views_prep_and_accept_promotion(self):
        # Create one owner-authored suggestion and one work item.
        sug = self.add("sug-iso", "Add docstring polish", "manual", "--bucket", "suggestion", "--requester", "alice")
        work = self.add("work-iso", "Real feature", "chat", "--requester", "bob")

        # Suggestion is excluded from default list and active/prep views.
        for extra in ([], ["--view", "triage"], ["--view", "ready"], ["--view", "waiting"],
                      ["--view", "snoozed"], ["--view", "future"], ["--view", "prep"],
                      ["--view", "telemetry"]):
            rows = self.ok("work-item", "list", *extra)
            self.assertNotIn(sug["id"], {r["id"] for r in rows}, f"leaked into list {extra}")

        q = self._q()
        self.assertNotIn(sug["id"], {r["id"] for r in q.prep_pending()})
        self.assertFalse(q.prep_eligible(sug["id"]))

        # Record a fresh prep directly on the suggestion so --view decide isolation is tested genuinely.
        q.prep_record(SimpleNamespace(
            id=sug["id"], by="agent",
            data={"type": "feature", "summary": "Polish docstring", "confidence": "high",
                  "digest": {"decision": "defer", "reason": "optional cleanup"}},
        ))
        self.assertEqual(self.ok("work-item", "show", sug["alias"])["prep_state"], "fresh")
        decide_rows = self.ok("work-item", "list", "--view", "decide")
        self.assertNotIn(sug["id"], {r["id"] for r in decide_rows})

        # Default list still includes the normal work item.
        self.assertEqual([r["id"] for r in self.ok("work-item", "list")], [work["id"]])

        # --view suggestions surfaces open suggestions cleanly.
        sug_rows = self.ok("work-item", "list", "--view", "suggestions")
        self.assertEqual([r["id"] for r in sug_rows], [sug["id"]])

        # Explicit decide --decision accept promotes suggestion -> work!
        self.ok("work-item", "decide", sug["alias"], "--decision", "accept",
                "--priority", "P2", "--auto-start", "--by", "alice")
        promoted = self.ok("work-item", "show", sug["alias"])
        self.assertEqual((promoted["bucket"], promoted["status"], promoted["auto_start"]),
                         ("work", "ready", True))

        # No longer in --view suggestions; now eligible for next() and start().
        self.assertEqual(self.ok("work-item", "list", "--view", "suggestions"), [])
        nxt = self.ok("work-item", "next")
        self.assertIsNotNone(nxt)
        self.assertEqual(nxt["id"], sug["id"])

        # Explicit decide --decision accept --queue-repro on a suggestion bug promotes bucket -> work.
        sug_bug = self.add("sug-bug-qr", "Minor log typo", "manual", "--bucket", "suggestion",
                           "--type", "bug", "--requester", "alice")
        qr_res = self.ok("work-item", "decide", sug_bug["alias"], "--decision", "accept",
                         "--priority", "P2", "--queue-repro", "--by", "alice")
        self.assertTrue(qr_res["queued_for_repro"])
        self.assertEqual(self.ok("work-item", "show", sug_bug["alias"])["bucket"], "work")

    def test_archive_stale_suggestion_without_confirm_and_history_recorded(self):
        now_dt = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        old_ts = (now_dt - dt.timedelta(days=90)).isoformat().replace("+00:00", "Z")
        fresh_ts = (now_dt - dt.timedelta(days=5)).isoformat().replace("+00:00", "Z")

        db = Data(self.env["LOOME_DATA_DB"])
        db.ensure()

        def raw(ref, title, status, ts, bucket, *, revisit_at=None):
            data = {
                "title": title, "project": "demo", "source": "manual", "ref": ref,
                "status": status, "bucket": bucket, "visibility": "private",
                "received_at": ts, "created_at": ts, "updated_at": ts,
                "history": [{"at": ts, "by": "test", "state": status}],
                "repos": [], "links": [],
            }
            if revisit_at is not None:
                data["revisit_at"] = revisit_at
            return db.add("work_item", data)["record"]

        future_revisit = (now_dt + dt.timedelta(days=10)).isoformat().replace("+00:00", "Z")
        past_revisit = (now_dt - dt.timedelta(days=1)).isoformat().replace("+00:00", "Z")
        cutoff_exact = (now_dt - dt.timedelta(days=30)).isoformat().replace("+00:00", "Z")
        cutoff_plus_1s = (now_dt - dt.timedelta(days=30) + dt.timedelta(seconds=1)).isoformat().replace("+00:00", "Z")

        old_intake_sug = raw("s-old-1", "Old intake sug", "intake", old_ts, "suggestion")
        old_def_sug = raw("s-old-2", "Old deferred sug", "deferred", old_ts, "suggestion", revisit_at=past_revisit)
        old_wait_sug = raw("s-old-3", "Old needs_info sug", "needs_info", old_ts, "suggestion")
        snoozed_def_sug = raw("s-snoozed-def", "Snoozed future deferred", "deferred", old_ts, "suggestion",
                              revisit_at=future_revisit)
        snoozed_wait_sug = raw("s-snoozed-wait", "Snoozed future needs_info", "needs_info", old_ts, "suggestion",
                               revisit_at=future_revisit)
        exact_cutoff_sug = raw("s-cutoff-eq", "Exact cutoff sug", "intake", cutoff_exact, "suggestion")
        just_after_cutoff_sug = raw("s-cutoff-plus1", "Just after cutoff sug", "intake", cutoff_plus_1s, "suggestion")
        fresh_sug = raw("s-fresh", "Fresh sug", "intake", fresh_ts, "suggestion")
        old_work = raw("w-old", "Old work", "intake", old_ts, "work")

        q = self._q()
        for bad_days in (-1, True, float("nan"), float("inf"), 1e20):
            with self.assertRaises(work_items.WorkItemError) as ctx:
                q.archive_stale(bucket="suggestion", days=bad_days, now_dt=now_dt)
            self.assertEqual(ctx.exception.code, "usage")

        dry = q.archive_stale(bucket="suggestion", days=30, dry_run=True, now_dt=now_dt)
        expected_ids = {old_intake_sug["id"], old_def_sug["id"], old_wait_sug["id"], exact_cutoff_sug["id"]}
        self.assertEqual(dry["count"], 4)
        self.assertEqual({r["id"] for r in dry["archived"]}, expected_ids)
        self.assertEqual(q.load(old_intake_sug["id"])[0]["status"], "intake")

        # Real CLI call (without --include-work --confirm) succeeds for --bucket suggestion
        # and archives exact cutoff while keeping cutoff+1s and future-revisit items untouched.
        res = q.archive_stale(bucket="suggestion", days=30, by="autopilot", now_dt=now_dt)
        self.assertEqual(res["count"], 4)
        self.assertEqual({r["id"] for r in res["archived"]}, expected_ids)

        for archived_rec in (old_intake_sug, old_def_sug, old_wait_sug, exact_cutoff_sug):
            loaded = self.ok("work-item", "show", archived_rec["id"])
            self.assertEqual(loaded["status"], "archived")
            self.assertEqual(loaded["reason_code"], "stale_suggestion")
            self.assertIn("idle suggestion item for >30d", loaded["archived_reason"])
            last_hist = loaded["history"][-1]
            self.assertEqual((last_hist["state"], last_hist["by"], last_hist["reason_code"]),
                             ("archived", "autopilot", "stale_suggestion"))

        # Future-revisit snoozed suggestions, cutoff+1s, fresh suggestion, and stale work stay open.
        for open_rec, exp_status in (
            (snoozed_def_sug, "deferred"),
            (snoozed_wait_sug, "needs_info"),
            (just_after_cutoff_sug, "intake"),
            (fresh_sug, "intake"),
            (old_work, "intake"),
        ):
            self.assertEqual(self.ok("work-item", "show", open_rec["id"])["status"], exp_status)

        # CLI `work-item archive-stale --bucket suggestion` works without --include-work --confirm.
        cli_dry = self.ok("work-item", "archive-stale", "--bucket", "suggestion", "--days", "30", "--dry-run")
        self.assertIsInstance(cli_dry["count"], int)

        # --view suggestions excludes archived items unless --status archived is passed; --reason-code finds them.
        sug_open_ids = {r["id"] for r in self.ok("work-item", "list", "--view", "suggestions")}
        self.assertEqual(sug_open_ids, {
            snoozed_def_sug["id"], snoozed_wait_sug["id"], just_after_cutoff_sug["id"], fresh_sug["id"],
        })
        by_rc = self.ok("work-item", "list", "--reason-code", "stale_suggestion")
        self.assertEqual({r["id"] for r in by_rc}, expected_ids)

        # days=0 boundary archives remaining fresh intake suggestion without touching future-revisit items.
        zero_res = q.archive_stale(bucket="suggestion", days=0, by="autopilot", now_dt=now_dt)
        self.assertEqual({r["id"] for r in zero_res["archived"]}, {just_after_cutoff_sug["id"], fresh_sug["id"]})
        self.assertEqual(self.ok("work-item", "show", fresh_sug["id"])["status"], "archived")


class SuggestionAutopilotConfigAndTickTests(DeliveryTestCase):
    def setUp(self):
        super().setUp()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        (self.sr / "config").mkdir()

    def test_autopilot_config_validates_suggestion_archive_ttl_days(self):
        defaults = autopilot_config.load(self.sr)
        self.assertEqual(defaults["suggestion_archive_ttl_days"], 30)

        cfg_file = self.sr / "config" / "autopilot.json"
        for ok_val in (None, 0, 7, 14.5, 36500):
            cfg_file.write_text(json.dumps({"suggestion_archive_ttl_days": ok_val}), encoding="utf-8")
            loaded = autopilot_config.load(self.sr)
            self.assertEqual(loaded["suggestion_archive_ttl_days"], ok_val)

        for bad_val in (-1, True, False, "30", 36501, 1e20, float("nan"), float("inf")):
            if isinstance(bad_val, float) and not __import__("math").isfinite(bad_val):
                with mock.patch("json.loads", return_value={"suggestion_archive_ttl_days": bad_val}):
                    cfg_file.write_text("{}", encoding="utf-8")
                    with self.assertRaises(autopilot_config.AutopilotConfigError):
                        autopilot_config.load(self.sr)
            else:
                cfg_file.write_text(json.dumps({"suggestion_archive_ttl_days": bad_val}), encoding="utf-8")
                with self.assertRaises(autopilot_config.AutopilotConfigError):
                    autopilot_config.load(self.sr)

    def test_autopilot_tick_archives_stale_suggestions_and_respects_guards(self):
        now_dt = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        old_ts = (now_dt - dt.timedelta(days=90)).isoformat().replace("+00:00", "Z")
        fresh_ts = (now_dt - dt.timedelta(days=5)).isoformat().replace("+00:00", "Z")

        class _Reader:
            def read(self):
                gib = 1024 ** 3
                return {"disk_free": 500 * gib, "disk_total": 1000 * gib, "compressed": 0,
                        "ram": 32 * gib, "swap_used": 0, "pressure": "normal"}

            def boot_time(self):
                return "boot-test"

        db = Data(self.env["LOOME_DATA_DB"])
        db.ensure()
        old_sug = db.add("work_item", {
            "title": "Old suggestion", "project": "demo", "source": "manual", "ref": "tick-old-1",
            "status": "intake", "bucket": "suggestion", "visibility": "private",
            "received_at": old_ts, "created_at": old_ts, "updated_at": old_ts,
            "history": [{"at": old_ts, "by": "test", "state": "intake"}],
            "repos": [], "links": [],
        })["record"]
        fresh_sug = db.add("work_item", {
            "title": "Fresh suggestion", "project": "demo", "source": "manual", "ref": "tick-fresh-1",
            "status": "intake", "bucket": "suggestion", "visibility": "private",
            "received_at": fresh_ts, "created_at": fresh_ts, "updated_at": fresh_ts,
            "history": [{"at": fresh_ts, "by": "test", "state": "intake"}],
            "repos": [], "links": [],
        })["record"]

        q = work_items.WorkItems(db, "demo", None)
        cfg_file = self.sr / "config" / "autopilot.json"
        reader = _Reader()
        env_patch = {**self.env, "LOOME_STATE_ROOT": str(self.sr)}

        with mock.patch.dict(os.environ, env_patch, clear=True):
            # 0a. Corrupt autopilot.json -> fails closed, skips _archive_stale_suggestions.
            cfg_file.write_text("{corrupt", encoding="utf-8")
            called: list[dict] = []
            out_bad = autopilot.tick(
                self.sr, now=now_dt, reader=reader, sched_cfg={},
                intake_archive_stale=lambda **kw: called.append(kw) or {},
            )
            self.assertTrue(out_bad["warnings"])
            self.assertFalse(out_bad["enabled"])
            self.assertIsNone(out_bad["archived_suggestions"])
            self.assertEqual(called, [])
            self.assertEqual(q.load(old_sug["id"])[0]["status"], "intake")

            # 0b. Disabled autopilot (enabled=False, even with numeric TTL) -> skips sweep.
            cfg_file.write_text(json.dumps({"enabled": False, "suggestion_archive_ttl_days": 30}), encoding="utf-8")
            out_disabled = autopilot.tick(
                self.sr, now=now_dt, reader=reader, sched_cfg={},
                intake_archive_stale=lambda **kw: called.append(kw) or {},
            )
            self.assertEqual(out_disabled["errors"], [])
            self.assertIsNone(out_disabled["archived_suggestions"])
            self.assertEqual(called, [])
            self.assertEqual(q.load(old_sug["id"])[0]["status"], "intake")

            # 1. Enabled, disabled TTL via null -> callback is never called, item stays intake.
            cfg_file.write_text(json.dumps({"enabled": True, "suggestion_archive_ttl_days": None}), encoding="utf-8")
            out_null = autopilot.tick(
                self.sr, now=now_dt, reader=reader, sched_cfg={},
                intake_archive_stale=lambda **kw: called.append(kw) or {},
            )
            self.assertEqual(out_null["errors"], [])
            self.assertIsNone(out_null["archived_suggestions"])
            self.assertEqual(called, [])
            self.assertEqual(q.load(old_sug["id"])[0]["status"], "intake")

            # 2. Enabled, without callback supplied -> skips cleanly.
            cfg_file.write_text(json.dumps({"enabled": True, "suggestion_archive_ttl_days": 30}), encoding="utf-8")
            out_no_cb = autopilot.tick(self.sr, now=now_dt, reader=reader, sched_cfg={})
            self.assertEqual(out_no_cb["errors"], [])
            self.assertIsNone(out_no_cb["archived_suggestions"])

            # 3. Enabled with intake_only -> skips _archive_stale_suggestions.
            out_only = autopilot.tick(
                self.sr, now=now_dt, reader=reader, sched_cfg={}, intake_only=old_sug["id"],
                intake_archive_stale=lambda **kw: called.append(kw) or {},
            )
            self.assertEqual(out_only["errors"], [])
            self.assertIsNone(out_only["archived_suggestions"])
            self.assertEqual(called, [])

            # 4. Enabled via default/numeric TTL + delivery.autopilot_hooks wiring: archives stale suggestion only.
            old_cwd = os.getcwd()
            os.chdir(self.repo)
            try:
                hooks = delivery_mod.autopilot_hooks(SimpleNamespace(config=None, db=self.env["LOOME_DATA_DB"]))
                out_run = autopilot.tick(
                    self.sr, now=now_dt, reader=reader, sched_cfg={},
                    intake_archive_stale=hooks["intake_archive_stale"],
                )
            finally:
                os.chdir(old_cwd)

            self.assertEqual(out_run["errors"], [])
            self.assertIsNotNone(out_run["archived_suggestions"])
            self.assertEqual(out_run["archived_suggestions"]["days"], 30)
            self.assertEqual(out_run["archived_suggestions"]["count"], 1)
            self.assertEqual([a["id"] for a in out_run["archived_suggestions"]["archived"]], [old_sug["id"]])
            self.assertEqual(q.load(old_sug["id"])[0]["status"], "archived")
            self.assertEqual(q.load(old_sug["id"])[0]["reason_code"], "stale_suggestion")
            self.assertEqual(q.load(fresh_sug["id"])[0]["status"], "intake")

            # 5. Subsequent tick with nothing stale returns count 0 and does not fail.
            old_cwd = os.getcwd()
            os.chdir(self.repo)
            try:
                hooks = delivery_mod.autopilot_hooks(SimpleNamespace(config=None, db=self.env["LOOME_DATA_DB"]))
                out_empty = autopilot.tick(
                    self.sr, now=now_dt, reader=reader, sched_cfg={},
                    intake_archive_stale=hooks["intake_archive_stale"],
                )
            finally:
                os.chdir(old_cwd)
            self.assertEqual(out_empty["errors"], [])
            self.assertEqual(out_empty["archived_suggestions"]["count"], 0)
            self.assertEqual(out_empty["archived_suggestions"]["archived"], [])

            # 6. delivery.autopilot_hooks without a project config falls back cleanly on ConfigError.
            old_cwd = os.getcwd()
            os.chdir(self.tmp)
            try:
                no_cfg_hooks = delivery_mod.autopilot_hooks(SimpleNamespace(config=None, db=self.env["LOOME_DATA_DB"]))
                fallback_res = no_cfg_hooks["intake_archive_stale"](
                    bucket="suggestion", days=30, by="autopilot", now_dt=now_dt,
                )
            finally:
                os.chdir(old_cwd)
            self.assertEqual(fallback_res, {"dry_run": False, "bucket": "suggestion", "days": 30,
                                            "count": 0, "archived": []})


if __name__ == "__main__":
    unittest.main()
