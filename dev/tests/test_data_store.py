"""Tests for the loome data store (core/store + adapters/sqlite/store).

Every test drives the real CLI through subprocess with a fake HOME and
throwaway databases and git repositories under a temporary directory.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CLI = REPO / "core" / "store" / "loome_data.py"
sys.path.insert(0, str(REPO / "core" / "store"))

import model  # noqa: E402


class DataStoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-data-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        home = self.tmp / "home"
        home.mkdir()
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("LOOME_DATA_DB", "LOOME_STATE_ROOT", "LOOME_STORE_ADAPTER")}
        self.env.update(HOME=str(home), GIT_CONFIG_GLOBAL=str(home / ".gitconfig"),
                        GIT_CONFIG_NOSYSTEM="1")
        self.a = self.tmp / "a.db"
        self.b = self.tmp / "b.db"

    def cli(self, *args, db=None, expect=0, stdin=None):
        env = dict(self.env)
        if db is not None:
            env["LOOME_DATA_DB"] = str(db)
        proc = subprocess.run([sys.executable, str(CLI), *map(str, args)], capture_output=True,
                              text=True, env=env, input=stdin, cwd=self.tmp)
        self.assertEqual(proc.returncode, expect, f"{args}: {proc.stdout}\n{proc.stderr}")
        return json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else proc.stdout

    def add(self, db, kind, title, *extra):
        out = self.cli("add", kind, "--title", title, *extra, db=db)
        return out["data"]["record"]


class TestModel(unittest.TestCase):
    def test_uuid7_layout(self):
        u = model.uuid7()
        self.assertEqual(u.version, 7)
        self.assertEqual(u.variant, uuid.RFC_4122)
        ids = [model.uuid7() for _ in range(200)]
        self.assertEqual(len(set(ids)), 200)

    def test_alias_and_kind(self):
        ident = model.new_id("decision")
        self.assertTrue(ident.startswith("dec-"))
        self.assertEqual(model.kind_of(ident), "decision")
        self.assertRegex(model.alias_of(ident), r"^D-[0-9a-f]{8}$")
        fb = model.new_id("feedback")
        self.assertTrue(fb.startswith("fb-"))
        self.assertRegex(model.alias_of(fb), r"^FB-[0-9a-f]{8}$")
        self.assertTrue(model.is_private(fb))
        self.assertTrue(model.is_private("feedback"))
        self.assertTrue(model.is_private("note"))
        wi = model.new_id("work_item")
        self.assertTrue(wi.startswith("wi-"))
        self.assertRegex(model.alias_of(wi), r"^WI-[0-9a-f]{8}$")
        self.assertTrue(model.is_private(wi))  # fails closed without data
        self.assertTrue(model.is_private("work_item", {"visibility": "private"}))
        self.assertFalse(model.is_private("work_item", {"visibility": "shared"}))
        self.assertFalse(model.is_private(wi, {"visibility": "shared"}))
        for removed in ("intake", "iteration", "task"):
            self.assertNotIn(removed, model.KINDS)

    def test_validate(self):
        with self.assertRaises(model.ModelError):
            model.validate("decision", {})
        with self.assertRaises(model.ModelError):
            model.validate("work_item", {"title": "x", "status": "nope"})
        with self.assertRaises(model.ModelError):
            model.validate("work_item", {"title": "x", "type": "story"})
        with self.assertRaises(model.ModelError):
            model.validate("work_item", {"title": "x", "visibility": "public"})
        with self.assertRaises(model.ModelError):
            model.validate("work_item", {"title": "x", "bucket": "other"})
        with self.assertRaises(model.ModelError):
            model.validate("decision", {"title": "x", "parent": model.new_id("work_item")})
        with self.assertRaises(model.ModelError):
            model.validate("work_item", {"title": "x", "parent": model.new_id("decision")})
        wi = model.validate("work_item", {"title": "x"})
        self.assertEqual((wi["type"], wi["status"], wi["visibility"]), ("feature", "intake", "private"))
        ready_wi = model.validate("work_item", {"title": "x", "status": "ready"})
        self.assertEqual(ready_wi["visibility"], "shared")
        tel_wi = model.validate("work_item", {"title": "x", "status": "ready", "bucket": "telemetry"})
        self.assertEqual(tel_wi["visibility"], "private")
        for pkey in model.PRIVATE_ONLY_WORK_ITEM_FIELDS:
            with self.subTest(private_field=pkey):
                with self.assertRaises(model.ModelError):
                    model.validate("work_item", {"title": "x", "visibility": "shared", pkey: {"k": 1}})
                # Allowed on private work_items; null is stripped cleanly even on shared.
                priv = model.validate("work_item", {"title": "x", "visibility": "private", pkey: {"k": 1}})
                self.assertIn(pkey, priv)
                clean = model.validate("work_item", {"title": "x", "visibility": "shared", pkey: None})
                self.assertNotIn(pkey, clean)


class TestRecords(DataStoreCase):
    def setUp(self):
        super().setUp()
        self.cli("init", db=self.a)

    def test_add_get_by_alias_and_prefix(self):
        rec = self.add(self.a, "decision", "use SQLite", "--set", "legacy=9.9.9/D-501")
        self.assertEqual(rec["rev"], 1)
        self.assertEqual(rec["data"]["status"], "proposed")
        for ref in (rec["id"], rec["alias"], rec["alias"].lower(), rec["id"][:12], "9.9.9/D-501"):
            self.assertEqual(self.cli("get", ref, db=self.a)["data"]["id"], rec["id"], ref)
        err = self.cli("get", "D-zzzzzzzz", db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "not_found")

    def test_ambiguous_prefix_lists_candidates(self):
        self.add(self.a, "decision", "one")
        self.add(self.a, "decision", "two")
        err = self.cli("get", "dec-", db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "not_found")  # under 6 characters: no prefix search
        err = self.cli("get", "dec-01", db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "ambiguous")
        self.assertEqual(len(err["error"]["candidates"]), 2)

    def test_work_item_parent_existence_and_cycle_rejection(self):
        epic = self.add(self.a, "work_item", "1.1.3", "--type", "epic", "--status", "ready")
        feat = self.add(self.a, "work_item", "feat", "--type", "feature", "--parent", epic["id"])
        task = self.add(self.a, "work_item", "task", "--type", "task", "--parent", feat["id"])

        # Missing parent is rejected.
        err = self.cli("add", "work_item", "--title", "orphan", "--parent", model.new_id("work_item"),
                       db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "invalid")

        # Self-parent on update and on add with explicit ID is rejected.
        err = self.cli("update", epic["id"], "--parent", epic["id"], db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "invalid")
        self_id = model.new_id("work_item")
        err = self.cli("add", "work_item", "--title", "self", "--id", self_id, "--parent", self_id,
                       db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "invalid")

        # 2-node cycle (epic -> feat -> epic) and 3-node cycle (epic -> task -> feat -> epic) rejected.
        err = self.cli("update", epic["id"], "--parent", feat["id"], db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "invalid")
        self.assertIn("cycle", err["error"]["message"])
        err = self.cli("update", epic["id"], "--parent", task["id"], db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "invalid")
        self.assertIn("cycle", err["error"]["message"])

        # Querying by --parent, --type, and --visibility.
        children = self.cli("q", "--kind", "work_item", "--parent", epic["alias"], db=self.a)["data"]
        self.assertEqual([r["id"] for r in children], [feat["id"]])
        roots = self.cli("q", "--kind", "work_item", "--parent", "none", db=self.a)["data"]
        self.assertEqual([r["id"] for r in roots], [epic["id"]])
        tasks = self.cli("q", "--kind", "work_item", "--type", "task", db=self.a)["data"]
        self.assertEqual([r["id"] for r in tasks], [task["id"]])
        shared = self.cli("q", "--kind", "work_item", "--visibility", "shared", db=self.a)["data"]
        self.assertEqual([r["id"] for r in shared], [epic["id"]])
        priv = self.cli("q", "--kind", "work_item", "--visibility", "private", db=self.a)["data"]
        self.assertEqual({r["id"] for r in priv}, {feat["id"], task["id"]})

    def test_work_item_shared_rejects_private_fields_and_dirty_history(self):
        # Clean private work_item (with provenance on linked feedback) promotes to shared cleanly.
        wi = self.add(self.a, "work_item", "clean item", "--project", "p")
        self.assertEqual(wi["data"]["visibility"], "private")
        fb = self.add(self.a, "feedback", "chat msg", "--project", "p",
                      "--set", 'channel_origin={"channel":"chat"}')
        self.cli("link", fb["alias"], "sources", wi["alias"], db=self.a)
        promoted = self.cli("update", wi["alias"], "--status", "ready", "--visibility", "shared",
                            db=self.a)["data"]["record"]
        self.assertEqual((promoted["data"]["status"], promoted["data"]["visibility"]), ("ready", "shared"))

        # Adding a shared work_item with any private-only field fails.
        err = self.cli("add", "work_item", "--title", "bad", "--visibility", "shared",
                       "--set", 'channel_origin={"c":"x"}', db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "invalid")

        # Updating a private work_item whose rev 1 carried channel_origin to shared fails (history protection).
        dirty = self.add(self.a, "work_item", "dirty item", "--project", "p",
                         "--set", 'channel_origin={"c":"x"}')
        err = self.cli("update", dirty["alias"], "--visibility", "shared",
                       "--set", "channel_origin=null", db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "invalid")
        self.assertIn("earlier version", err["error"]["message"])

    def test_update_rev_check_and_history(self):
        rec = self.add(self.a, "decision", "d")
        out = self.cli("update", rec["alias"], "--status", "decided", "--expect-rev", "1", db=self.a)
        self.assertEqual(out["data"]["record"]["rev"], 2)
        err = self.cli("update", rec["alias"], "--status", "rejected", "--expect-rev", "1",
                       db=self.a, expect=3)
        self.assertEqual(err["error"]["current_rev"], 2)
        same = self.cli("update", rec["alias"], "--status", "decided", db=self.a)
        self.assertFalse(same["data"]["changed"])
        hist = self.cli("history", rec["alias"], db=self.a)["data"]
        self.assertEqual([v["data"]["status"] for v in hist], ["proposed", "decided"])

    def test_op_id_is_idempotent(self):
        first = self.cli("add", "decision", "--title", "d", "--op-id", "op-1", db=self.a)
        again = self.cli("add", "decision", "--title", "d", "--op-id", "op-1", db=self.a)
        self.assertEqual(first["data"]["record"]["id"], again["data"]["record"]["id"])
        self.assertTrue(again["data"]["replayed"])
        err = self.cli("add", "decision", "--title", "other", "--op-id", "op-1", db=self.a, expect=3)
        self.assertEqual(err["error"]["code"], "conflict")
        self.assertEqual(len(self.cli("q", "--kind", "decision", db=self.a)["data"]), 1)

    def test_dry_run_writes_nothing(self):
        self.cli("add", "decision", "--title", "d", "--dry-run", db=self.a)
        self.assertEqual(self.cli("q", db=self.a)["data"], [])

    def test_links_supersede_and_queries(self):
        it = self.add(self.a, "work_item", "1.1.3", "--type", "epic", "--status", "ready", "--project", "repo-a")
        old = self.add(self.a, "decision", "old", "--set", 'scopes=["repo-a:src/pages/**"]')
        new = self.add(self.a, "decision", "new", "--set", 'scopes=["repo-a:src/pages/mall/*.ts"]')
        self.cli("link", new["alias"], "supersedes", old["alias"], db=self.a)
        self.cli("link", new["alias"], "applies_to", it["alias"], db=self.a)
        again = self.cli("link", new["alias"], "applies_to", it["alias"], db=self.a)
        self.assertFalse(again["data"]["changed"])

        hits = self.cli("q", "--path", "repo-a:src/pages/mall/a.ts", "--fields", "alias", db=self.a)["data"]
        self.assertEqual(hits, [{"alias": new["alias"]}])
        hits = self.cli("q", "--path", "repo-a:src/pages/mall/a.ts", "--include-superseded",
                        db=self.a)["data"]
        self.assertEqual({h["alias"] for h in hits}, {new["alias"], old["alias"]})
        linked = self.cli("q", "--linked", it["alias"], "--rel", "applies_to", db=self.a)["data"]
        self.assertEqual([x["id"] for x in linked], [new["id"]])
        self.assertEqual(len(self.cli("q", "--project", "repo-a", db=self.a)["data"]), 1)
        self.assertEqual(len(self.cli("q", "--text", "NEW", db=self.a)["data"]), 1)

        # --repo: a record listing the repo in `repos`, or with a scope in it.
        web = self.add(self.a, "research", "web only", "--set", 'repos=["web"]')
        hits = {h["alias"] for h in self.cli("q", "--repo", "web", db=self.a)["data"]}
        self.assertEqual(hits, {web["alias"]})
        hits = {h["alias"] for h in self.cli("q", "--repo", "repo-a", db=self.a)["data"]}
        self.assertEqual(hits, {new["alias"]})
        self.assertEqual(self.cli("q", "--repo", "api", db=self.a)["data"], [])

        self.cli("unlink", new["alias"], "supersedes", old["alias"], db=self.a)
        hits = self.cli("q", "--kind", "decision", db=self.a)["data"]
        self.assertEqual(len(hits), 2)
        err = self.cli("link", new["alias"], "Bad Rel", old["alias"], db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "invalid")

    def test_usage_errors_are_envelopes(self):
        for args in (("add", "bogus"), ("frobnicate",), ("update",)):
            err = self.cli(*args, db=self.a, expect=2)
            self.assertEqual(err["error"]["code"], "usage", args)

    def test_chinese_and_json_stdin(self):
        payload = json.dumps({"title": "示例标题", "body": "按次计费"})
        rec = self.cli("add", "decision", "--data", "-", db=self.a, stdin=payload)["data"]["record"]
        self.assertEqual(rec["data"]["title"], "示例标题")
        self.assertEqual(len(self.cli("q", "--text", "计费", db=self.a)["data"]), 1)


class TestCompactOutput(DataStoreCase):
    """get/q flags that replace the pipes, scripts and loops agents wrapped around them."""

    def setUp(self):
        super().setUp()
        self.cli("init", db=self.a)
        long = "long answer " * 40
        self.old = self.add(self.a, "decision", "Old rule", "--status", "decided",
                            "--set", f"decision={long}", "--set", "decided_at=2026-11-20",
                            "--set", 'legacy=["x/D-1"]')
        self.new = self.add(self.a, "decision", "Narrower rule", "--status", "proposed",
                            "--set", "question=Which one?")

    def test_brief_keeps_what_a_lookup_reads_and_clips(self):
        self.cli("link", self.new["alias"], "revises", self.old["alias"], db=self.a)
        rows = self.cli("q", "--kind", "decision", "--brief", db=self.a)["data"]
        row = next(r for r in rows if r.get("number") == "D-1")
        self.assertEqual((row["number"], row["full_number"], row["status"], row["date"]),
                         ("D-1", "x/D-1", "decided", "2026-11-20"))
        self.assertEqual(len(row["text"]), 101)
        self.assertTrue(row["text"].endswith("…"))
        self.assertEqual(row["revised_by"][0]["alias"], self.new["alias"])
        self.assertNotIn("data", row)
        self.assertNotIn("superseded_by", row)  # empty keys are left out
        other = next(r for r in rows if r.get("alias") == self.new["alias"])
        self.assertEqual(other["text"], "Which one?")

    def test_get_several_refs_and_clip(self):
        self.cli("link", self.new["alias"], "revises", self.old["alias"], db=self.a)
        out = self.cli("get", "x/D-1", self.new["alias"], "--clip", "0", db=self.a)
        self.assertEqual([r.get("number") or r["alias"] for r in out["data"]], ["D-1", self.new["alias"]])
        self.assertEqual(out["data"][0]["text"], "long answer " * 40)
        self.assertEqual(out["data"][0]["revised_by"][0]["alias"], self.new["alias"])
        self.assertEqual(len(self.cli("get", "x/D-1", "--clip", "10", db=self.a)["data"]["text"]), 11)
        full = self.cli("get", "x/D-1", db=self.a)["data"]  # one ref, no flag: unchanged
        self.assertIn("links", full)
        self.assertIn("data", full)
        both = self.cli("get", "x/D-1", self.new["alias"], db=self.a)["data"]
        self.assertTrue(all("links" in r for r in both))

    def test_get_keeps_the_found_records_when_one_ref_is_wrong(self):
        out = self.cli("get", "x/D-1", "x/D-999", "--brief", db=self.a)
        self.assertEqual(out["data"][1]["error"], "not_found")
        self.assertEqual(out["data"][0]["number"], "D-1")
        self.assertIn("x/D-999", out["warnings"][0])
        err = self.cli("get", "x/D-998", "x/D-999", db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "not_found")

    def test_limit_offset_and_flag_clashes(self):
        out = self.cli("q", "--kind", "decision", "--limit", "1", "--brief", db=self.a)
        self.assertEqual(len(out["data"]), 1)
        self.assertIn("showing 1 of 2", out["warnings"][0])
        rest = self.cli("q", "--kind", "decision", "--offset", "1", "--brief", db=self.a)
        self.assertEqual(len(rest["data"]), 1)
        self.assertNotEqual(rest["data"][0]["title"], out["data"][0]["title"])
        self.assertEqual(self.cli("q", "--kind", "decision", db=self.a)["warnings"], [])
        self.cli("q", "--brief", "--fields", "title", db=self.a, expect=2)
        self.cli("q", "--clip", "5", "--fields", "title", db=self.a, expect=2)
        self.cli("q", "--limit", "-1", db=self.a, expect=2)

    def test_output_leads_with_the_users_number(self):
        self.cli("link", self.old["alias"], "revises", self.new["alias"], db=self.a)
        intake = self.add(self.a, "work_item", "Ask", "--set", 'legacy=["IN-20261128-001"]')
        brief = self.cli("get", "x/D-1", "--brief", db=self.a)["data"]
        self.assertEqual(list(brief)[:2], ["number", "full_number"])
        self.assertNotIn(self.old["alias"], json.dumps(brief))  # nothing to report in its place
        item = self.cli("get", intake["alias"], "--brief", db=self.a)["data"]
        self.assertEqual((list(item)[0], item["number"]), ("number", "IN-20261128-001"))
        self.assertNotIn("full_number", item)
        self.assertNotIn("alias", item)
        unnumbered = self.cli("get", self.new["alias"], "--brief", db=self.a)["data"]
        self.assertEqual(list(unnumbered)[0], "alias")
        self.assertEqual(unnumbered["revised_by"], [{"number": "D-1", "full_number": "x/D-1"}])
        # Full records, queries, field selections and history of links keep the alias, after the number.
        for args in (("get", "x/D-1"), ("get", "x/D-1", "--fields", "alias,title"),):
            self.assertEqual(list(self.cli(*args, db=self.a)["data"])[:3],
                             ["number", "full_number", "alias"], args)
        rows = self.cli("q", "--kind", "decision", db=self.a)["data"]
        numbered = next(r for r in rows if "number" in r)
        self.assertEqual(list(numbered)[:3], ["number", "full_number", "alias"])
        reviser = next(r for r in rows if "number" not in r)["revised_by"][0]
        self.assertEqual(list(reviser)[:3], ["number", "full_number", "alias"])


class TestDecisionLabels(DataStoreCase):
    """Decision `type`, `scope` and `repos` labels (principles-and-process.md, decision labels)."""

    def setUp(self):
        super().setUp()
        self.cli("init", db=self.a)

    def test_labels_are_validated_and_old_records_stay_valid(self):
        self.assertEqual(model.validate("decision", {"title": "x"}).get("type"), None)
        ok = model.validate("decision", {"title": "x", "type": "technical", "scope": "project",
                                         "repos": "app"})
        self.assertEqual((ok["type"], ok["scope"], ok["repos"]), ("technical", "project", ["app"]))
        for bad in ({"type": "design"}, {"scope": "team"}, {"type": ["product"]}):
            with self.assertRaises(model.ModelError):
                model.validate("decision", {"title": "x", **bad})
        # Other kinds keep whatever `type` means to them.
        self.assertEqual(model.validate("note", {"title": "x", "type": "any"})["type"], "any")
        out = self.cli("add", "decision", "--title", "x", "--set", "type=design", db=self.a, expect=1)
        self.assertEqual(out["error"]["code"], "invalid")

    def test_q_type_filters_and_brief_shows_the_label(self):
        legacy = self.add(self.a, "decision", "Old unlabelled", "--status", "decided")
        product = self.add(self.a, "decision", "Price shows per lesson", "--status", "decided",
                           "--set", "type=product", "--set", "scope=project", "--set", 'repos=["app"]')
        tech = self.add(self.a, "decision", "Cache prices client side", "--set", "type=technical")
        self.assertEqual(tech["data"]["status"], "proposed")  # technical: provisional until handoff

        def aliases(*args):
            return {r["alias"] for r in self.cli("q", "--kind", "decision", *args, db=self.a)["data"]}

        self.assertEqual(aliases("--type", "product"), {product["alias"]})
        self.assertEqual(aliases("--type", "technical", "--status", "proposed"), {tech["alias"]})
        self.assertEqual(aliases("--type", "none"), {legacy["alias"]})
        self.add(self.a, "work_item", "Not a decision")
        self.assertEqual({r["alias"] for r in self.cli("q", "--type", "none", db=self.a)["data"]},
                         {legacy["alias"]})  # work_items always have a type; unlabelled decisions match none
        self.assertEqual(aliases("--type", "product", "--repo", "app"), {product["alias"]})
        self.assertEqual(len(aliases()), 3)  # no --type: labelled and unlabelled alike
        self.cli("q", "--type", "design", db=self.a, expect=2)
        rows = self.cli("q", "--kind", "decision", "--brief", db=self.a)["data"]
        by_alias = {r["alias"]: r for r in rows}
        self.assertEqual(by_alias[product["alias"]]["type"], "product")
        self.assertNotIn("type", by_alias[legacy["alias"]])

    def test_engineer_revises_a_technical_decision_with_a_reason(self):
        tech = self.add(self.a, "decision", "Cache prices client side", "--set", "type=technical")
        new = self.add(self.a, "decision", "Prices come from the server", "--status", "decided",
                       "--set", "type=technical",
                       "--set", "reason=the price changes during a sale; a client cache shows stale prices")
        self.cli("link", new["alias"], "revises", tech["alias"], db=self.a)
        row = next(r for r in self.cli("q", "--type", "technical", "--brief", db=self.a)["data"]
                   if r["alias"] == tech["alias"])
        self.assertEqual(row["revised_by"][0]["alias"], new["alias"])
        # A label can be cleared again, which brings the record back to the unlabelled list.
        self.cli("update", tech["alias"], "--set", "type=null", db=self.a)
        self.assertIn(tech["alias"], {r["alias"] for r in self.cli("q", "--type", "none", db=self.a)["data"]})


class TestMerge(DataStoreCase):
    def setUp(self):
        super().setUp()
        self.cli("init", db=self.a)
        self.cli("init", db=self.b)

    def test_union_of_independent_records(self):
        a1 = self.add(self.a, "decision", "from a")
        b1 = self.add(self.b, "decision", "from b")
        self.cli("link", b1["alias"], "relates", "https://example.invalid/x", db=self.b)
        report = self.cli("merge", self.b, db=self.a)["data"]
        self.assertEqual(report["added"], [b1["id"]])
        self.assertEqual(report["conflicts"], [])
        ids = {r["id"] for r in self.cli("q", db=self.a)["data"]}
        self.assertEqual(ids, {a1["id"], b1["id"]})
        links = self.cli("get", b1["alias"], db=self.a)["data"]["links"]["out"]
        self.assertEqual(links, [{"rel": "relates", "dst": "https://example.invalid/x"}])
        again = self.cli("merge", self.b, db=self.a)["data"]
        self.assertEqual((again["added"], again["versions"], again["link_events"]), ([], 0, 0))

    def test_fast_forward_both_ways(self):
        rec = self.add(self.a, "decision", "d")
        self.cli("merge", self.a, db=self.b)
        self.cli("update", rec["alias"], "--status", "decided", db=self.b)
        report = self.cli("merge", self.b, db=self.a)["data"]
        self.assertEqual(report["fast_forwarded"], [rec["id"]])
        self.assertEqual(self.cli("get", rec["alias"], db=self.a)["data"]["data"]["status"], "decided")
        back = self.cli("merge", self.a, db=self.b)["data"]
        self.assertEqual(back["fast_forwarded"], [])
        self.assertEqual(back["unchanged"], 1)

    def test_identical_edits_do_not_conflict(self):
        rec = self.add(self.a, "decision", "d")
        self.cli("merge", self.a, db=self.b)
        self.cli("update", rec["alias"], "--status", "decided", db=self.a)
        self.cli("update", rec["alias"], "--status", "decided", db=self.b)
        report = self.cli("merge", self.b, db=self.a)["data"]
        self.assertEqual(report["conflicts"], [])

    def test_divergent_edits_conflict_then_resolve(self):
        rec = self.add(self.a, "decision", "d")
        self.cli("merge", self.a, db=self.b)
        self.cli("update", rec["alias"], "--status", "decided", db=self.a)
        self.cli("update", rec["alias"], "--status", "rejected", db=self.b)
        report = self.cli("merge", self.b, db=self.a)
        self.assertEqual(report["data"]["conflicts"], [rec["id"]])
        self.assertTrue(report["warnings"])
        # Ours stays the head until the conflict is settled; edits are refused meanwhile.
        self.assertEqual(self.cli("get", rec["alias"], db=self.a)["data"]["data"]["status"], "decided")
        self.cli("update", rec["alias"], "--set", "x=1", db=self.a, expect=3)
        details = self.cli("conflicts", db=self.a)["data"]
        self.assertEqual((details[0]["ours"]["data"]["status"], details[0]["theirs"]["data"]["status"]),
                         ("decided", "rejected"))
        out = self.cli("resolve", rec["alias"], "--take", "theirs", db=self.a)["data"]["record"]
        self.assertEqual((out["data"]["status"], out["rev"], out["conflicts"]), ("rejected", 3, []))
        # The other side fast-forwards to the resolution: no new conflict.
        back = self.cli("merge", self.a, db=self.b)["data"]
        self.assertEqual((back["fast_forwarded"], back["conflicts"]), ([rec["id"]], []))
        self.assertEqual(self.cli("conflicts", db=self.b)["data"], [])

    def test_conflicts_travel_with_merges(self):
        rec = self.add(self.a, "decision", "d")
        self.cli("merge", self.a, db=self.b)
        self.cli("update", rec["alias"], "--status", "decided", db=self.a)
        self.cli("update", rec["alias"], "--status", "rejected", db=self.b)
        self.cli("merge", self.b, db=self.a)
        c = self.tmp / "c.db"
        self.cli("init", db=c)
        report = self.cli("merge", self.a, db=c)["data"]
        self.assertEqual(report["conflicts"], [rec["id"]])

    def test_link_add_and_remove_union(self):
        d1 = self.add(self.a, "decision", "d1")
        d2 = self.add(self.a, "decision", "d2")
        self.cli("link", d1["alias"], "relates", d2["alias"], db=self.a)
        self.cli("merge", self.a, db=self.b)
        self.cli("unlink", d1["alias"], "relates", d2["alias"], db=self.b)
        self.cli("link", d1["alias"], "blocks", d2["alias"], db=self.a)
        self.cli("merge", self.b, db=self.a)
        self.cli("merge", self.a, db=self.b)
        for db in (self.a, self.b):
            out = self.cli("get", d1["alias"], db=db)["data"]["links"]["out"]
            self.assertEqual(out, [{"rel": "blocks", "dst": d2["id"]}], db)

    def test_private_records_and_links_stay_isolated(self):
        priv_wi = self.add(self.a, "work_item", "private request", "--project", "p")
        shared_wi = self.add(self.a, "work_item", "shared feature", "--project", "p",
                             "--status", "ready", "--visibility", "shared")
        fb = self.add(self.a, "feedback", "raw chat excerpt", "--project", "p",
                      "--set", 'channel_origin={"channel":"dingtalk"}')
        dec = self.add(self.a, "decision", "d", "--project", "p")
        self.cli("link", fb["alias"], "sources", shared_wi["alias"], db=self.a)
        self.cli("link", priv_wi["alias"], "blocks_release", shared_wi["alias"], db=self.a)
        self.cli("link", dec["alias"], "relates", priv_wi["alias"], db=self.a)
        self.cli("link", dec["alias"], "applies_to", shared_wi["alias"], db=self.a)

        # Merge without --include-private skips feedback, private work_item, and all links touching them.
        report = self.cli("merge", self.a, db=self.b)["data"]
        self.assertEqual(report["skipped_private"], 2)
        self.assertEqual({r["id"] for r in self.cli("q", db=self.b)["data"]}, {dec["id"], shared_wi["id"]})
        self.assertEqual(self.cli("get", dec["alias"], db=self.b)["data"]["links"]["out"],
                         [{"rel": "applies_to", "dst": shared_wi["id"]}])
        self.assertEqual(self.cli("get", shared_wi["alias"], db=self.b)["data"]["links"]["in"],
                         [{"rel": "applies_to", "src": dec["id"]}])

        # export --project p never contains feedback, private work_item, or links with private src/dst.
        proj_out = self.tmp / "proj.jsonl"
        self.cli("export", "--project", "p", "--stable", "--out", proj_out, db=self.a)
        proj_items = [json.loads(line) for line in proj_out.read_text(encoding="utf-8").splitlines()]
        proj_heads = {x["id"] for x in proj_items if x["type"] == "head"}
        self.assertEqual(proj_heads, {dec["id"], shared_wi["id"]})
        proj_links = [(x["src"], x["rel"], x["dst"]) for x in proj_items if x["type"] == "link_event"]
        self.assertEqual(proj_links, [(dec["id"], "applies_to", shared_wi["id"])])
        proj_text = proj_out.read_text(encoding="utf-8")
        self.assertNotIn("raw chat excerpt", proj_text)
        self.assertNotIn("private request", proj_text)
        self.assertNotIn(fb["id"], proj_text)
        self.assertNotIn(priv_wi["id"], proj_text)

        # export --user carries feedback, private work_item, and their outgoing links to shared WI-.
        user_out = self.tmp / "user.jsonl"
        self.cli("export", "--user", "--stable", "--out", user_out, db=self.a)
        user_items = [json.loads(line) for line in user_out.read_text(encoding="utf-8").splitlines()]
        user_heads = {x["id"] for x in user_items if x["type"] == "head"}
        self.assertEqual(user_heads, {fb["id"], priv_wi["id"]})
        user_links = {(x["src"], x["rel"], x["dst"]) for x in user_items if x["type"] == "link_event"}
        self.assertEqual(user_links, {
            (fb["id"], "sources", shared_wi["id"]),
            (priv_wi["id"], "blocks_release", shared_wi["id"]),
        })

        # Merge with --include-private brings in everything.
        self.cli("merge", self.a, "--include-private", db=self.b)
        self.assertEqual(len(self.cli("q", db=self.b)["data"]), 4)

    def test_telemetry_work_item_locality_and_promotion(self):
        raw_tel = self.add(self.a, "work_item", "raw noise", "--project", "p",
                           "--set", "bucket=telemetry")
        promoted_tel = self.add(self.a, "work_item", "promoted signal", "--project", "p",
                                "--set", "bucket=telemetry")
        self.cli("update", promoted_tel["alias"], "--status", "ready", db=self.a)
        self.assertEqual(self.cli("get", promoted_tel["alias"], db=self.a)["data"]["data"]["visibility"], "private")

        user_default = self.tmp / "user-default.jsonl"
        self.cli("export", "--user", "--stable", "--out", user_default, db=self.a)
        heads = {json.loads(l)["id"] for l in user_default.read_text().splitlines()
                 if json.loads(l)["type"] == "head"}
        self.assertEqual(heads, {promoted_tel["id"]})

        user_with_tel = self.tmp / "user-tel.jsonl"
        self.cli("export", "--user", "--include-telemetry", "--stable", "--out", user_with_tel, db=self.a)
        heads_all = {json.loads(l)["id"] for l in user_with_tel.read_text().splitlines()
                     if json.loads(l)["type"] == "head"}
        self.assertEqual(heads_all, {raw_tel["id"], promoted_tel["id"]})

    def test_work_item_and_feedback_auto_merge_additive_seen(self):
        wi = self.add(self.a, "work_item", "dedup signal", "--set", 'seen=[{"at":"2026-01-01T00:00:00Z","n":1}]')
        fb = self.add(self.a, "feedback", "dedup fb", "--set", 'seen_versions=["v1"]')
        self.cli("merge", self.a, "--include-private", db=self.b)
        self.cli("update", wi["alias"], "--set", 'seen=[{"at":"2026-01-01T00:00:00Z","n":1},{"at":"2026-01-02T00:00:00Z","n":2}]',
                 "--set", "updated_at=2026-01-02T00:00:00Z", db=self.a)
        self.cli("update", wi["alias"], "--set", 'seen=[{"at":"2026-01-01T00:00:00Z","n":1},{"at":"2026-01-03T00:00:00Z","n":3}]',
                 "--set", "updated_at=2026-01-03T00:00:00Z", db=self.b)
        self.cli("update", fb["alias"], "--set", 'seen_versions=["v1","v2"]', db=self.a)
        self.cli("update", fb["alias"], "--set", 'seen_versions=["v1","v3"]', db=self.b)
        rep = self.cli("merge", self.b, "--include-private", db=self.a)["data"]
        self.assertEqual(rep["conflicts"], [])
        self.assertEqual(set(rep["auto_merged"]), {wi["id"], fb["id"]})
        merged_wi = self.cli("get", wi["alias"], db=self.a)["data"]["data"]
        self.assertEqual(len(merged_wi["seen"]), 3)
        self.assertEqual(merged_wi["updated_at"], "2026-01-03T00:00:00Z")
        merged_fb = self.cli("get", fb["alias"], db=self.a)["data"]["data"]
        self.assertEqual(merged_fb["seen_versions"], ["v1", "v2", "v3"])

    def test_export_and_import_round_trip(self):
        rec = self.add(self.a, "decision", "d")
        self.cli("update", rec["alias"], "--status", "decided", db=self.a)
        it = self.add(self.a, "work_item", "1.1.3", "--type", "epic", "--status", "ready")
        self.cli("link", rec["alias"], "applies_to", it["alias"], db=self.a)
        self.add(self.a, "note", "private")
        out = self.tmp / "x.jsonl"
        self.cli("export", "--out", out, db=self.a)
        text = out.read_text(encoding="utf-8")
        self.assertNotIn("private", text)
        report = self.cli("merge", out, db=self.b)["data"]
        self.assertEqual(len(report["added"]), 2)
        got = self.cli("get", rec["alias"], db=self.b)["data"]
        self.assertEqual((got["rev"], got["data"]["status"]), (2, "decided"))
        self.assertEqual(len(self.cli("history", rec["alias"], db=self.b)["data"]), 2)

    def test_projects_lists_the_slugs_of_the_project_part(self):
        self.add(self.a, "decision", "one", "--project", "beta")
        self.add(self.a, "decision", "two", "--project", "alpha")
        self.add(self.a, "work_item", "three", "--status", "ready", "--set", 'projects=["alpha","gamma"]')
        self.add(self.a, "decision", "no project")
        self.add(self.a, "work_item", "private", "--project", "secret")
        self.add(self.a, "feedback", "private fb", "--project", "secret-fb")
        self.assertEqual(self.cli("projects", db=self.a)["data"], ["alpha", "beta", "gamma"])

    def test_versions_keep_branch_and_repo_outside_the_hash(self):
        import sqlite3  # noqa: PLC0415
        repo = self.tmp / "work-repo"
        repo.mkdir()
        for args in (("init", "-q", "-b", "side"), ("config", "user.email", "t@e.x"), ("config", "user.name", "t"),
                     ("commit", "-q", "--allow-empty", "-m", "x")):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=self.env)

        def run_in(cwd, *args, db):
            env = dict(self.env, LOOME_DATA_DB=str(db))
            p = subprocess.run([sys.executable, str(CLI), *map(str, args)], capture_output=True, text=True,
                               env=env, cwd=cwd)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            return json.loads(p.stdout)["data"]

        # An older store without the table is upgraded in place, and writes outside git add nothing.
        run_in(self.tmp, "init", db=self.a)
        con = sqlite3.connect(self.a)
        con.execute("DROP TABLE version_ctx")
        con.commit()
        con.close()
        plain = run_in(self.tmp, "add", "decision", "--title", "plain", "--project", "p", db=self.a)["record"]
        self.assertNotIn("branch", run_in(self.tmp, "history", plain["alias"], db=self.a)[0])
        rec = run_in(repo, "add", "decision", "--title", "on side", "--project", "p", db=self.a)["record"]
        first = run_in(repo, "history", rec["alias"], db=self.a)[0]
        self.assertEqual((first["branch"], first["repo"]), ("side", "work-repo"))
        # The hash is the one the fields alone give (so branch-less copies merge as the same version).
        self.assertEqual(first["hash"], model.version_hash(first["id"], first["kind"], first["parents"],
                                                           first["data"], first["rev"]))
        found = run_in(self.tmp, "q", "--branch", "side", db=self.a)
        self.assertEqual([r["id"] for r in found], [first["id"]])
        self.assertEqual(found[0]["branch_versions"][0]["at"], first["at"])
        self.assertEqual(run_in(self.tmp, "q", "--branch", "nowhere", db=self.a), [])
        # Export and merge carry the context.
        out = self.tmp / "ctx.jsonl"
        run_in(self.tmp, "export", "--out", out, db=self.a)
        run_in(self.tmp, "init", db=self.b)
        run_in(self.tmp, "merge", out, db=self.b)
        self.assertEqual(run_in(self.tmp, "history", rec["alias"], db=self.b)[0]["branch"], "side")

    def test_branch_and_repo_converge_when_the_same_version_is_merged(self):
        repo = self.tmp / "ctx-repo"
        repo.mkdir()
        for args in (("init", "-q", "-b", "side"), ("config", "user.email", "t@e.x"), ("config", "user.name", "t"),
                     ("commit", "-q", "--allow-empty", "-m", "x")):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=self.env)
        env = dict(self.env, LOOME_DATA_DB=str(self.a))
        subprocess.run([sys.executable, str(CLI), "init"], check=True, capture_output=True, env=env, cwd=repo)
        subprocess.run([sys.executable, str(CLI), "add", "decision", "--title", "t", "--project", "p"],
                       check=True, capture_output=True, env=env, cwd=repo)
        full = self.tmp / "full.jsonl"
        self.cli("export", "--stable", "--out", full, db=self.a)

        def variant(name, mutate):
            lines = []
            for line in full.read_text().splitlines():
                item = json.loads(line)
                if item["type"] == "version":
                    mutate(item)
                lines.append(json.dumps(item, sort_keys=True))
            path = self.tmp / f"{name}.jsonl"
            path.write_text("\n".join(lines) + "\n")
            return path

        bare = variant("bare", lambda v: (v.pop("branch"), v.pop("repo")))
        other = variant("other", lambda v: v.update(branch="zzz"))

        def merged(*sources):
            db = self.tmp / f"m{len(list(self.tmp.glob('m*.db')))}.db"
            self.cli("init", db=db)
            for src in sources:
                self.cli("merge", src, db=db)
            out = self.tmp / (db.stem + ".jsonl")
            self.cli("export", "--stable", "--out", out, db=db)
            return out.read_bytes()

        self.assertEqual(merged(bare, full), merged(full, bare))
        self.assertEqual(merged(bare, full), full.read_bytes())  # the one with a context fills the other
        self.assertEqual(merged(full, other), merged(other, full))
        self.assertIn(b'"branch": "side"', merged(other, full))  # the smaller of the two wins

    def test_tampered_export_is_rejected(self):
        self.add(self.a, "decision", "d")
        out = self.tmp / "x.jsonl"
        self.cli("export", "--out", out, db=self.a)
        out.write_text(out.read_text(encoding="utf-8").replace('"title": "d"', '"title": "e"'),
                       encoding="utf-8")
        err = self.cli("merge", out, db=self.b, expect=1)
        self.assertIn("hash check", err["error"]["message"])
        self.assertEqual(self.cli("q", db=self.b)["data"], [])

    def _export(self):
        out = self.tmp / "x.jsonl"
        self.cli("export", "--out", out, db=self.a)
        return out, [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]

    def _write(self, path, items):
        path.write_text("\n".join(json.dumps(i, ensure_ascii=False) for i in items) + "\n",
                        encoding="utf-8")

    def test_head_pointing_at_another_record_is_rejected(self):
        d1 = self.add(self.a, "decision", "one")
        self.add(self.a, "decision", "two")
        out, items = self._export()
        heads = [i for i in items if i["type"] == "head"]
        heads[1]["head"] = heads[0]["head"] if heads[1]["id"] != d1["id"] else heads[1]["head"]
        heads[0]["head"] = heads[1]["head"] if heads[0]["id"] != d1["id"] else heads[0]["head"]
        self._write(out, items)
        err = self.cli("merge", out, db=self.b, expect=1)
        self.assertEqual(err["error"]["code"], "invalid")
        self.assertEqual(self.cli("q", db=self.b)["data"], [])

    def test_dangling_conflict_is_rejected(self):
        rec = self.add(self.a, "decision", "d")
        out, items = self._export()
        end = items.pop()
        items.append({"type": "conflict", "id": rec["id"], "theirs": "0" * 64,
                      "detected_at": "2026-01-01T00:00:00Z"})
        end["counts"]["conflict"] += 1
        items.append(end)
        self._write(out, items)
        err = self.cli("merge", out, db=self.b, expect=1)
        self.assertEqual(err["error"]["code"], "invalid")

    def test_truncated_export_is_rejected(self):
        self.add(self.a, "decision", "d")
        out, items = self._export()
        self._write(out, items[:-1])
        err = self.cli("merge", out, db=self.b, expect=1)
        self.assertIn("truncated", err["error"]["message"])

    def test_tampered_rev_is_rejected(self):
        self.add(self.a, "decision", "d")
        out, items = self._export()
        for i in items:
            if i["type"] == "version":
                i["rev"] = 7
        self._write(out, items)
        err = self.cli("merge", out, db=self.b, expect=1)
        self.assertIn("hash check", err["error"]["message"])

    def test_newer_head_from_same_side_replaces_old_conflict(self):
        rec = self.add(self.a, "decision", "d")
        self.cli("merge", self.a, db=self.b)
        self.cli("update", rec["alias"], "--status", "decided", db=self.a)
        self.cli("update", rec["alias"], "--status", "rejected", db=self.b)
        self.cli("merge", self.b, db=self.a)
        self.cli("update", rec["alias"], "--set", "note=later", db=self.b)
        self.cli("merge", self.b, db=self.a)
        details = self.cli("conflicts", db=self.a)["data"]
        self.assertEqual(len(details), 1)
        self.assertEqual(details[0]["theirs"]["data"].get("note"), "later")
        out = self.cli("resolve", rec["alias"], "--take", "theirs", db=self.a)["data"]["record"]
        self.assertEqual(out["data"]["note"], "later")

    def test_merge_dry_run(self):
        self.add(self.b, "decision", "d")
        self.cli("merge", self.b, "--dry-run", db=self.a)
        self.assertEqual(self.cli("q", db=self.a)["data"], [])


class GitRepoCase(DataStoreCase):
    def git(self, *args, check=True):
        proc = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True,
                              env=self.env)
        if check and proc.returncode != 0:
            raise AssertionError(f"git {args}: {proc.stdout}{proc.stderr}")
        return proc

    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")
        driver = f"{sys.executable} {CLI} merge-driver %O %A %B"
        self.git("config", "merge.loome-data.driver", driver)
        (self.repo / ".gitattributes").write_text("*.db -diff -text merge=loome-data\n")
        self.db = self.repo / "data.db"
        self.cli("init", db=self.db)
        self.base = self.add(self.db, "decision", "base")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")


class TestGitMergeDriver(GitRepoCase):
    def test_clean_merge_of_two_branches(self):
        self.git("checkout", "-qb", "other")
        theirs = self.add(self.db, "decision", "on other")
        self.git("commit", "-qam", "other")
        self.git("checkout", "-q", "main")
        ours = self.add(self.db, "decision", "on main")
        self.git("commit", "-qam", "main")
        self.git("merge", "-q", "--no-edit", "other")
        ids = {r["id"] for r in self.cli("q", db=self.db)["data"]}
        self.assertEqual(ids, {self.base["id"], ours["id"], theirs["id"]})

    def test_conflicting_merge_stops_until_resolved(self):
        self.git("checkout", "-qb", "other")
        self.cli("update", self.base["alias"], "--status", "rejected", db=self.db)
        self.git("commit", "-qam", "other")
        self.git("checkout", "-q", "main")
        self.cli("update", self.base["alias"], "--status", "decided", db=self.db)
        self.git("commit", "-qam", "main")
        proc = self.git("merge", "--no-edit", "other", check=False)
        self.assertNotEqual(proc.returncode, 0)
        conflicts = self.cli("conflicts", db=self.db)["data"]
        self.assertEqual([c["id"] for c in conflicts], [self.base["id"]])
        self.cli("resolve", self.base["alias"], "--take", "ours", db=self.db)
        self.git("add", "data.db")
        self.git("commit", "-qm", "merge")
        self.assertEqual(self.cli("conflicts", db=self.db)["data"], [])


class TestSetupAndReports(GitRepoCase):
    def setUp(self):
        super().setUp()
        # Replace the test's own registration with the one setup-merge writes.
        self.git("config", "--local", "--remove-section", "merge.loome-data")
        (self.repo / ".gitattributes").unlink()
        self.git("add", "-A")
        self.git("commit", "-qm", "drop test registration")

    def setup_merge(self, *extra):
        return self.cli("setup-merge", "--repo", self.repo, *extra)["data"]

    def test_setup_is_clone_local_and_idempotent(self):
        tracked = self.git("ls-files").stdout
        self.setup_merge("--pattern", "*.db")
        self.setup_merge("--pattern", "*.db")
        attrs = (self.repo / ".git" / "info" / "attributes").read_text()
        self.assertEqual(attrs.count("merge=loome-data"), 1)
        self.assertIn("merge-driver %O %A %B", self.git("config", "--local", "merge.loome-data.driver").stdout)
        self.assertEqual(self.git("status", "--porcelain").stdout, "")
        self.assertEqual(self.git("ls-files").stdout, tracked)
        (self.repo / ".git" / "info" / "attributes").write_text(attrs + "*.png binary\n")
        self.setup_merge("--remove")
        self.assertEqual((self.repo / ".git" / "info" / "attributes").read_text(), "*.png binary\n")
        self.assertNotEqual(self.git("config", "--local", "merge.loome-data.driver", check=False).returncode, 0)

    def test_driver_merge_writes_report_in_git_dir(self):
        self.setup_merge("--pattern", "*.db")
        self.git("checkout", "-qb", "other")
        self.cli("update", self.base["alias"], "--status", "rejected", db=self.db)
        self.git("commit", "-qam", "other")
        self.git("checkout", "-q", "main")
        self.cli("update", self.base["alias"], "--status", "decided", db=self.db)
        self.git("commit", "-qam", "main")
        proc = self.git("merge", "--no-edit", "other", check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("1 conflict(s)", proc.stdout + proc.stderr)
        reports = list((self.repo / ".git" / "loome" / "merge-reports").glob("merge-*.json"))
        self.assertEqual(len(reports), 1)
        body = json.loads(reports[0].read_text())
        self.assertEqual(body["mode"], "git-driver")
        c = body["conflicts"][0]
        self.assertEqual((c["ours"]["data"]["status"], c["theirs"]["data"]["status"]), ("decided", "rejected"))
        self.assertNotIn("merge-reports", self.git("status", "--porcelain").stdout)

    def test_driver_merges_jsonl_exports(self):
        self.setup_merge()
        export = self.repo / "project.loome.jsonl"
        self.cli("export", "--out", export, db=self.db)
        self.git("add", "-A")
        self.git("commit", "-qm", "export")
        self.git("checkout", "-qb", "other")
        theirs = self.add(self.db, "decision", "on other")
        self.cli("export", "--out", export, db=self.db)
        self.git("commit", "-qam", "other")
        self.git("checkout", "-q", "main")
        self.git("checkout", "-q", "--", "data.db")
        main_db = self.tmp / "main.db"
        self.cli("init", db=main_db)
        self.cli("merge", export, db=main_db)
        ours = self.add(main_db, "decision", "on main")
        self.cli("export", "--out", export, db=main_db)
        self.git("commit", "-qm", "main", "--", "project.loome.jsonl")
        self.git("merge", "-q", "--no-edit", "other")
        check = self.tmp / "check.db"
        self.cli("init", db=check)
        self.cli("merge", export, db=check)
        ids = {r["id"] for r in self.cli("q", db=check)["data"]}
        self.assertEqual(ids, {self.base["id"], ours["id"], theirs["id"]})

    def test_conflicted_jsonl_resolves_in_place(self):
        self.setup_merge()
        export = self.repo / "project.loome.jsonl"
        self.cli("export", "--out", export, db=self.db)
        self.git("add", "-A")
        self.git("commit", "-qm", "export")
        self.git("checkout", "-qb", "other")
        self.cli("update", self.base["alias"], "--status", "rejected", db=export)
        self.git("commit", "-qam", "other")
        self.git("checkout", "-q", "main")
        self.cli("update", self.base["alias"], "--status", "decided", db=export)
        self.git("commit", "-qam", "main")
        proc = self.git("merge", "--no-edit", "other", check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual([c["id"] for c in self.cli("conflicts", db=export)["data"]], [self.base["id"]])
        self.cli("resolve", self.base["alias"], "--take", "theirs", db=export)
        self.assertEqual(self.cli("conflicts", db=export)["data"], [])
        self.assertEqual(self.cli("get", self.base["alias"], db=export)["data"]["data"]["status"], "rejected")
        self.git("add", "project.loome.jsonl")
        self.git("commit", "-qm", "merge")

    def test_manual_merge_report_outside_git(self):
        a, b = self.tmp / "x" / "a.db", self.tmp / "x" / "b.db"
        self.cli("init", db=a)
        self.cli("init", db=b)
        self.add(b, "decision", "d")
        out = self.cli("merge", b, db=a)["data"]
        report = Path(out["report"])
        self.assertEqual(report.parent, self.tmp / "x" / "merge-reports")
        self.assertEqual(json.loads(report.read_text())["summary"]["added"], 1)


class TestConcurrency(DataStoreCase):
    def test_parallel_writers_lose_nothing(self):
        self.cli("init", db=self.a)
        rec = self.add(self.a, "decision", "shared")

        def writer(n):
            out = []
            for i in range(10):
                proc = subprocess.run(
                    [sys.executable, str(CLI), "add", "decision", "--title", f"w{n}-{i}"],
                    capture_output=True, text=True, env={**self.env, "LOOME_DATA_DB": str(self.a)})
                out.append(proc.returncode)
                proc = subprocess.run(
                    [sys.executable, str(CLI), "update", rec["id"], "--expect-rev", "1",
                     "--set", f"w{n}={i}"],
                    capture_output=True, text=True, env={**self.env, "LOOME_DATA_DB": str(self.a)})
                out.append(("u", proc.returncode))
            return out

        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(writer, range(4)))
        adds = [c for r in results for c in r if not isinstance(c, tuple)]
        updates = [c[1] for r in results for c in r if isinstance(c, tuple)]
        self.assertEqual(adds, [0] * 40)
        # Exactly one update can win against rev 1; the rest see a conflict, never a silent overwrite.
        self.assertEqual(updates.count(0), 1)
        self.assertEqual(updates.count(3), 39)
        self.assertEqual(len(self.cli("q", db=self.a)["data"]), 41)
        self.assertEqual(self.cli("get", rec["id"], db=self.a)["data"]["rev"], 2)


class TestDefaultLocation(DataStoreCase):
    def test_without_install_asks_for_a_path(self):
        proc = subprocess.run([sys.executable, str(CLI), "init"], capture_output=True, text=True,
                              env=self.env, cwd=self.tmp)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("no loome install", json.loads(proc.stdout)["error"]["message"])

    def test_installed_copy_uses_state_root(self):
        home = Path(self.env["HOME"])
        proc = subprocess.run([sys.executable, str(REPO / "install" / "loome.py"), "install"],
                              capture_output=True, text=True, env=self.env, cwd=self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        installed = home / ".loome" / "core" / "store" / "loome_data.py"
        self.assertTrue(installed.is_file())
        run = lambda *a, **env: subprocess.run(  # noqa: E731
            [sys.executable, str(installed), *a], capture_output=True, text=True,
            env={**self.env, **env}, cwd=self.tmp)
        self.assertEqual(run("init").returncode, 0)
        self.assertTrue((home / ".loome" / "local" / "data" / "loome.db").is_file())
        state = self.tmp / "state"
        self.assertEqual(run("init", LOOME_STATE_ROOT=str(state)).returncode, 0)
        self.assertTrue((state / "data" / "loome.db").is_file())


if __name__ == "__main__":
    unittest.main()


class TestImport(DataStoreCase):
    """loome data import --from iteration-record, against a small synthetic workspace."""

    def setUp(self):
        super().setUp()
        self.cli("init", db=self.a)
        ws = self.ws = self.tmp / "ws"
        it = ws / "project" / "iterations" / "9.9.9-示例迭代"
        (it / "decisions").mkdir(parents=True)
        (ws / "project" / "repositories.md").write_text(
            "| 仓库 | 路径 |\n|---|---|\n"
            "| [backend/svc_a](https://git.example.invalid/backend/svc_a) | `../svc_a` |\n",
            encoding="utf-8")
        (it / "index.md").write_text(
            "# 9.9.9 示例迭代\n\n"
            "- **迭代**：[x](https://www.tapd.cn/1/prong/iterations/card_view/5550001)\n"
            "- **需求来源**：[完整 PRD](https://www.tapd.cn/1/prong/stories/view/7770000)\n\n"
            "| 需求 | 标注 |\n|---|---|\n"
            "| [子需求甲](https://www.tapd.cn/1/prong/stories/view/7770001) | 新增 |\n"
            "| [子需求乙](https://www.tapd.cn/1/prong/stories/view/7770002) | 修改 |\n\n"
            "| 编号 | 设计项 | 要点 | 文档 |\n|---|---|---|---|\n"
            "| T-01 | 第一项 | 要点 | 草稿 |\n",
            encoding="utf-8")
        (it / "decisions" / "decided-D001-D200.md").write_text(
            "# 已决定\n\n| 编号 | 日期 | 问题 | 决定（原话） | 状态 |\n|---|---|---|---|---|\n"
            "| D-01 | 2026-01-01 | 旧问题 | “旧答” | 被 D-03 取代 |\n"
            "| D-02 | 2026-01-01 | 改 svc_a 的接口？ | “改” | 已决定；T-01 |\n"
            "| D-03 | 2026-01-02 | D-01 的含义 | “新答” | 已决定，取代 D-01 |\n"
            "| D-04 | 2026-01-02 | 同上 | “补充” | 已决定 |\n"
            "| D-05 | 2026-01-02 | 同上：另一个点 | “答” | 已决定 |\n"
            "| D-07 | 2026-01-03 | 改主意 | “不要了” | 已决定，推翻 D-05 |\n"
            "| D-08 | 2026-01-03 | 细化 | “部分改” | 已决定；取代 D-02 中“改”的范围 |\n"
            "| D-09 | 2026-01-03 | 写法 | “换” | 已决定；原写法作废 |\n"
            "| D-06 | 坏行 | 只有四列 |\n",
            encoding="utf-8")
        intake = ws / "local" / "intake" / "items"
        intake.mkdir(parents=True)
        (intake / "IN-1.json").write_text(json.dumps(
            {"id": "IN-1", "title": "一个诉求", "links": ["https://example.invalid/x", "some/path.md#D-1"],
             "requirement": "7770000", "state": "new", "history": []}, ensure_ascii=False), encoding="utf-8")
        req = ws / "local" / "requirements"
        (req / "7770000").mkdir(parents=True)
        (req / "7770000" / "notes.md").write_text("# notes\n", encoding="utf-8")
        (req / "other-req").mkdir()
        (req / "other-req" / "record.md").write_text("# 另一个需求\n", encoding="utf-8")

    def run_import(self, expect=0):
        return self.cli("import", "--from", "iteration-record", "--root", self.ws, "--project", "proj-a",
                        db=self.a, expect=expect)

    def test_import_maps_and_reports(self):
        out = self.run_import()
        r = out["data"]
        self.assertTrue(out["warnings"])
        reasons = " / ".join(i["reason"] for i in r["issues"])
        self.assertIn("expected 5 columns", reasons)
        self.assertIn("同上 with no text", reasons)
        self.assertIn("同上 with its own text", reasons)
        self.assertIn("unknown status", reasons)
        self.assertIn("推翻 or 作废 without a decision", reasons)

        it = self.cli("get", "9.9.9", db=self.a)["data"]
        self.assertEqual((it["kind"], it["data"]["type"], it["data"]["visibility"],
                          it["data"]["tapd_story"], it["data"]["workdir"]),
                         ("work_item", "epic", "shared", "7770000", "local/requirements/7770000"))
        tasks = self.cli("q", "--kind", "work_item", "--type", "task", db=self.a)["data"]
        self.assertEqual(sorted(t["data"]["title"] for t in tasks), ["T-01 第一项", "子需求乙", "子需求甲"])
        self.assertTrue(all(t["data"]["parent"] == it["id"] for t in tasks))

        # D-01 is superseded by D-03 and D-05 overturned by D-07; D-08 only revises D-02.
        active = self.cli("q", "--kind", "decision", db=self.a)["data"]
        self.assertEqual(sorted(d["data"]["legacy"][0] for d in active),
                         ["9.9.9/D-02", "9.9.9/D-03", "9.9.9/D-04", "9.9.9/D-07", "9.9.9/D-08", "9.9.9/D-09"])
        d8 = self.cli("get", "9.9.9/D-08", db=self.a)["data"]
        d2_id = self.cli("get", "9.9.9/D-02", db=self.a)["data"]["id"]
        self.assertIn({"rel": "revises", "dst": d2_id}, d8["links"]["out"])
        d4 = self.cli("get", "9.9.9/D-04", db=self.a)["data"]
        self.assertEqual(d4["data"]["title"], "D-01 的含义")  # copied from the previous row
        d2 = self.cli("get", "9.9.9/D-02", db=self.a)["data"]
        self.assertEqual(d2["data"]["repos"], ["svc_a"])
        rels = {(l["rel"], l["dst"]) for l in d2["links"]["out"]}
        t01 = self.cli("get", "9.9.9/T-01", db=self.a)["data"]["id"]
        self.assertIn(("applies_to", t01), rels)
        self.assertIn(("applies_to", it["id"]), rels)

        intake = self.cli("get", "IN-1", db=self.a)["data"]
        self.assertEqual((intake["kind"], intake["data"]["visibility"], intake["data"]["status"],
                          intake["data"]["parent"]),
                         ("work_item", "private", "intake", it["id"]))
        out_links = {(l["rel"], l["dst"]) for l in intake["links"]["out"]}
        self.assertIn(("source", "some/path.md#D-1"), out_links)
        other = self.cli("get", "other-req", db=self.a)["data"]
        self.assertEqual((other["data"]["title"], other["data"]["status"]), ("另一个需求", "ready"))

    def test_import_splits_private_provenance_into_feedback_sidecar(self):
        intake_dir = self.ws / "local" / "intake" / "items"
        (intake_dir / "IN-2.json").write_text(json.dumps(
            {"id": "IN-2", "title": "群聊反馈", "state": "accepted",
             "channel_origin": {"channel": "dingtalk", "chat_id": "cid-1"},
             "reports": [{"text": "raw quote"}], "history": []},
            ensure_ascii=False), encoding="utf-8")
        self.run_import()
        wi = self.cli("get", "IN-2", db=self.a)["data"]
        self.assertEqual((wi["kind"], wi["data"]["status"], wi["data"]["visibility"]),
                         ("work_item", "ready", "private"))
        for pkey in model.PRIVATE_ONLY_WORK_ITEM_FIELDS:
            self.assertNotIn(pkey, wi["data"])
        fbs = self.cli("q", "--kind", "feedback", db=self.a)["data"]
        self.assertEqual(len(fbs), 1)
        fb = self.cli("get", fbs[0]["alias"], db=self.a)["data"]
        self.assertEqual(fb["data"]["channel_origin"], {"channel": "dingtalk", "chat_id": "cid-1"})
        self.assertIn({"rel": "sources", "dst": wi["id"]}, fb["links"]["out"])
        # Because private fields were split to FB-, promoting the imported WI to shared succeeds cleanly!
        promoted = self.cli("update", wi["alias"], "--visibility", "shared", db=self.a)["data"]["record"]
        self.assertEqual(promoted["data"]["visibility"], "shared")

    def test_import_is_idempotent_and_updates_changed_rows(self):
        first = self.run_import()["data"]
        again = self.run_import()["data"]
        self.assertEqual((again["created"], again["updated"], again["links_added"]), (0, 0, 0))
        self.assertEqual(again["unchanged"], first["created"])
        rev = self.cli("get", "9.9.9/D-02", db=self.a)["data"]["rev"]
        f = next((self.ws / "project" / "iterations").glob("*/decisions/decided-D001-D200.md"))
        f.write_text(f.read_text(encoding="utf-8").replace("| “改” |", "| “改，并通知” |"), encoding="utf-8")
        third = self.run_import()["data"]
        self.assertEqual((third["created"], third["updated"]), (0, 1))
        d2 = self.cli("get", "9.9.9/D-02", db=self.a)["data"]
        self.assertEqual((d2["rev"], d2["data"]["words"]), (rev + 1, "“改，并通知”"))

    def test_two_decisions_sharing_a_number_import_idempotently(self):
        f = next((self.ws / "project" / "iterations").glob("*/decisions/decided-D001-D200.md"))
        with f.open("a", encoding="utf-8") as fh:
            fh.write("| D-02 | 2026-01-04 | 撞号的另一条 | “另答” | 已决定 |\n")
        first = self.run_import()["data"]
        self.assertTrue(any("D-02" in i["reason"] and "more than one row" in i["reason"]
                            for i in first["issues"]))
        rows = [r for r in self.cli("q", "--kind", "decision", db=self.a)["data"]
                if r.get("number") == "D-02"]
        self.assertEqual(sorted(r["data"]["title"] for r in rows), ["撞号的另一条", "改 svc_a 的接口？"])
        self.assertEqual(len({r["alias"] for r in rows}), 2)
        heads = {r["alias"]: r["head"] for r in rows}
        for _ in range(2):
            again = self.run_import()["data"]
            self.assertEqual((again["created"], again["updated"], again["links_added"],
                              again["links_removed"]), (0, 0, 0, 0))
        for alias, head in heads.items():
            self.assertEqual(self.cli("get", alias, db=self.a)["data"]["head"], head)
        err = self.cli("get", "9.9.9/D-02", db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "ambiguous")

    def test_number_shared_across_two_decision_files_imports_idempotently(self):
        d = next((self.ws / "project" / "iterations").glob("*/decisions"))
        (d / "decided-D201-D400.md").write_text(
            "| 编号 | 日期 | 问题 | 原话 | 状态 |\n|---|---|---|---|---|\n"
            "| D-02 | 2026-01-05 | 另一文件的撞号 | “答” | 已决定 |\n"
            "| D-02 | 2026-01-05 | 同上 | “再答” | 已决定 |\n"
            "| D-02 | 2026-01-05 |  | “空” | 已决定 |\n", encoding="utf-8")
        first = self.run_import()["data"]
        by_reason = {(i.get("key"), i["reason"].split(";")[0]) for i in first["issues"]
                     if "decided-D201-D400.md" in i.get("source", "")}
        # Issues name the suffixed record the row becomes; the skipped empty row names no key.
        self.assertIn(("decision:9.9.9/D-02#2", "D-02 is used by more than one row"), by_reason)
        self.assertIn(("decision:9.9.9/D-02#3", "同上 with no text"), by_reason)
        self.assertIn((None, "D-02: empty question"), by_reason)
        rows = [r for r in self.cli("q", "--kind", "decision", db=self.a)["data"]
                if r.get("number") == "D-02"]
        self.assertEqual(sorted(r["data"]["title"] for r in rows),
                         ["另一文件的撞号", "另一文件的撞号", "改 svc_a 的接口？"])
        self.assertEqual(len({r["alias"] for r in rows}), 3)
        heads = {r["alias"]: r["head"] for r in rows}
        for _ in range(2):
            again = self.run_import()["data"]
            self.assertEqual((again["created"], again["updated"], again["links_added"],
                              again["links_removed"]), (0, 0, 0, 0))
        self.assertEqual({r["alias"]: r["head"] for r in self.cli("q", "--kind", "decision", db=self.a)["data"]
                          if r.get("number") == "D-02"}, heads)

    def test_duplicate_key_in_one_run_is_reported_and_stays_stable(self):
        f = self.ws / "project" / "iterations" / "9.9.9-示例迭代" / "index.md"
        with f.open("a", encoding="utf-8") as fh:
            fh.write("| T-01 | 撞号的设计项 | 要点 | 草稿 |\n")
        first = self.run_import()["data"]
        self.assertTrue(any("duplicate import key" in i["reason"] for i in first["issues"]))
        again = self.run_import()["data"]
        self.assertEqual((again["created"], again["updated"]), (0, 0))
        tasks = self.cli("q", "--kind", "work_item", "--type", "task", db=self.a)["data"]
        self.assertEqual(sorted(t["data"]["title"] for t in tasks), ["T-01 第一项", "子需求乙", "子需求甲"])

    def test_imports_on_two_machines_converge(self):
        self.cli("init", db=self.b)
        self.run_import()
        self.cli("import", "--from", "iteration-record", "--root", self.ws, "--project", "proj-a", db=self.b)
        report = self.cli("merge", self.b, db=self.a)["data"]
        self.assertEqual((report["added"], report["conflicts"]), ([], []))

    def test_source_changes_keep_loome_edits_and_prune_links(self):
        self.run_import()
        t01 = self.cli("get", "9.9.9/T-01", db=self.a)["data"]
        self.cli("update", t01["id"], "--status", "in_progress", db=self.a)
        idx = next((self.ws / "project" / "iterations").glob("*/index.md"))
        idx.write_text(idx.read_text(encoding="utf-8").replace("| 第一项 | 要点 |", "| 第一项 | 新要点 |")
                       .replace("card_view/5550001", "card_view/x"), encoding="utf-8")
        f = next((self.ws / "project" / "iterations").glob("*/decisions/decided-D001-D200.md"))
        f.write_text(f.read_text(encoding="utf-8").replace("已决定；T-01", "已决定"), encoding="utf-8")
        report = self.run_import()["data"]
        self.assertGreaterEqual(report["links_removed"], 1)
        t01 = self.cli("get", "9.9.9/T-01", db=self.a)["data"]
        self.assertEqual(t01["data"]["status"], "in_progress")  # loome edit kept
        self.assertIn("新要点", t01["data"]["body"])
        it = self.cli("get", "9.9.9", db=self.a)["data"]
        self.assertNotIn("tapd_iteration", it["data"])  # gone from the source, so cleared
        d2 = self.cli("get", "9.9.9/D-02", db=self.a)["data"]
        self.assertNotIn(t01["id"], [l["dst"] for l in d2["links"]["out"]])
        again = self.run_import()["data"]
        self.assertEqual((again["updated"], again["links_added"], again["links_removed"]), (0, 0, 0))

    def test_link_removed_on_one_machine_stays_removed_after_merge(self):
        self.cli("init", db=self.b)
        self.run_import()
        self.cli("import", "--from", "iteration-record", "--root", self.ws, "--project", "proj-a", db=self.b)
        f = next((self.ws / "project" / "iterations").glob("*/decisions/decided-D001-D200.md"))
        f.write_text(f.read_text(encoding="utf-8").replace("被 D-03 取代", "已决定")
                     .replace("已决定，取代 D-01", "已决定"), encoding="utf-8")
        self.run_import()
        self.cli("merge", self.a, db=self.b)
        self.cli("merge", self.b, db=self.a)
        for db in (self.a, self.b):
            d1 = self.cli("get", "9.9.9/D-01", db=db)["data"]
            self.assertEqual([l for l in d1["links"]["in"] if l["rel"] == "supersedes"], [], db)
            dups = self.cli("get", "9.9.9/D-02", db=db)["data"]["links"]["out"]
            self.assertEqual(len(dups), len({(l["rel"], l["dst"]) for l in dups}), db)

    def test_conflicted_record_does_not_abort_import(self):
        self.cli("init", db=self.b)
        self.run_import()
        self.cli("merge", self.a, db=self.b)
        self.cli("update", "9.9.9/D-02", "--status", "rejected", db=self.a)
        self.cli("update", "9.9.9/D-02", "--status", "proposed", db=self.b)
        self.cli("merge", self.b, db=self.a)
        f = next((self.ws / "project" / "iterations").glob("*/decisions/decided-D001-D200.md"))
        f.write_text(f.read_text(encoding="utf-8").replace("已决定；T-01", "已决定"), encoding="utf-8")
        out = self.run_import()["data"]
        self.assertTrue(any("conflict" in i["reason"] for i in out["issues"]))

    def test_prune_keeps_links_added_by_hand(self):
        f = next((self.ws / "project" / "iterations").glob("*/decisions/decided-D001-D200.md"))
        orig = f.read_text(encoding="utf-8")
        f.write_text(orig.replace("被 D-03 取代", "已决定").replace("已决定，取代 D-01", "已决定"), encoding="utf-8")
        self.run_import()
        self.cli("link", "9.9.9/D-03", "supersedes", "9.9.9/D-01", db=self.a)  # by hand
        f.write_text(orig, encoding="utf-8")
        self.run_import()
        f.write_text(orig.replace("被 D-03 取代", "已决定").replace("已决定，取代 D-01", "已决定"), encoding="utf-8")
        self.run_import()
        d1 = self.cli("get", "9.9.9/D-01", db=self.a)["data"]
        self.assertEqual([l["rel"] for l in d1["links"]["in"] if l["rel"] == "supersedes"], ["supersedes"])

    def test_superseded_by_several(self):
        f = next((self.ws / "project" / "iterations").glob("*/decisions/decided-D001-D200.md"))
        f.write_text(f.read_text(encoding="utf-8").replace("被 D-03 取代", "被 D-03、D-04 取代"), encoding="utf-8")
        self.run_import()
        d1 = self.cli("get", "9.9.9/D-01", db=self.a)["data"]
        srcs = {self.cli("get", r, db=self.a)["data"]["id"] for r in ("9.9.9/D-03", "9.9.9/D-04")}
        self.assertEqual({l["src"] for l in d1["links"]["in"] if l["rel"] == "supersedes"}, srcs)

    def test_unknown_importer(self):
        err = self.cli("import", "--from", "nope", "--root", self.ws, "--project", "p", db=self.a, expect=2)
        self.assertIn("iteration-record", err["error"]["message"])


class TestDecisionLookup(DataStoreCase):
    """Regression for the A/B screen's decision-lookup-02: revised decisions must not read as current.

    The rows copy the status-column shapes of that task's fixture (workspace 1.1.2): a replaced
    row ("被 D-12 取代"), two rows narrowed by a later "修订 D-x", and a neighbouring rule that
    is linked to nothing.
    """

    def setUp(self):
        super().setUp()
        self.cli("init", db=self.a)
        ws = self.ws = self.tmp / "ws"
        it = ws / "project" / "iterations" / "9.9.8-咨询分配"
        (it / "decisions").mkdir(parents=True)
        (it / "index.md").write_text("# 9.9.8 咨询分配\n", encoding="utf-8")
        (it / "decisions" / "decided-D001-D500.md").write_text(
            "# 已决定\n\n| 编号 | 日期 | 问题 | 决定（原话） | 状态 |\n|---|---|---|---|---|\n"
            "| D-03 | 2026-01-01 | 多校区课程的咨询给谁 | “给第一个校区” | 被 D-12 取代 |\n"
            "| D-12 | 2026-01-02 | 多校区且没选校区 | “进待分配” | 已决定，取代 D-03 |\n"
            "| D-190 | 2026-01-03 | 待分配谁能认领 | “总校和开课校区都能认领” | 已决定 |\n"
            "| D-417 | 2026-01-04 | 意向校区为空时谁能看到待分配 | “只在总校” | "
            "已决定：意向校区为空时只在总校可见。修订 D-190（开课校区不再能看、不能认领） |\n"
            "| D-418 | 2026-01-04 | 没选校区能否转购课 | “先设校区” | 已决定：须总校先设意向校区 |\n"
            "| D-440 | 2026-01-05 | 老师接待资格 | “都能被分配” | 已决定：老师都能被分配、在 App 认领待分配 |\n"
            "| D-442 | 2026-01-06 | 普通老师能看到哪些咨询 | “按 PRD” | "
            "已决定：PRD 无认领，待分配由有权管理人员分配；修订 D-440 里“在 App 认领” |\n",
            encoding="utf-8")
        self.cli("import", "--from", "iteration-record", "--root", ws, "--project", "p", db=self.a)

    def lookup(self, *extra, text="待分配"):
        rows = self.cli("q", "--kind", "decision", "--text", text, *extra, db=self.a)["data"]
        return {r["data"]["legacy"][0].split("/")[1]: r for r in rows}

    def legacy_of(self, refs):
        return sorted(l for ref in refs for l in ref["legacy"])

    def test_replaced_drop_out_and_revised_are_marked(self):
        self.assertNotIn("D-03", self.lookup(text="校区"))
        self.assertIn("D-12", self.lookup(text="校区"))
        found = self.lookup()
        self.assertEqual(self.legacy_of(found["D-190"]["revised_by"]), ["9.9.8/D-417"])
        self.assertEqual(self.legacy_of(found["D-440"]["revised_by"]), ["9.9.8/D-442"])
        for current in ("D-12", "D-417", "D-442"):
            with self.subTest(decision=current):
                self.assertNotIn("revised_by", found[current])
                self.assertNotIn("superseded_by", found[current])

    def test_include_superseded_names_the_replacement(self):
        found = self.lookup("--include-superseded", text="校区")
        self.assertEqual(self.legacy_of(found["D-03"]["superseded_by"]), ["9.9.8/D-12"])

    def test_fields_can_select_the_marks(self):
        rows = self.cli("q", "--kind", "decision", "--text", "认领", "--fields", "legacy,revised_by",
                        db=self.a)["data"]
        marked = {r["legacy"][0]: r["revised_by"] for r in rows}
        self.assertEqual(self.legacy_of(marked["9.9.8/D-190"]), ["9.9.8/D-417"])
        self.assertIsNone(marked["9.9.8/D-417"])

    def test_text_searches_the_decision_fields(self):
        # iteration-record.md keeps a decision's content in these fields, not in body.
        for field in ("question", "recommendation", "decision", "user_words"):
            with self.subTest(field=field):
                word = f"zq{field.replace('_', '')}"
                rec = self.add(self.a, "decision", "untitled", "--set", f"{field}=use {word} here")
                rows = self.cli("q", "--kind", "decision", "--text", word, db=self.a)["data"]
                self.assertEqual([r["alias"] for r in rows], [rec["alias"]])

    def test_router_carries_the_lookup_rule(self):
        # The screen's arm B never opened iteration-record.md, so the rule must be always-on.
        router = (REPO / "core" / "router.md").read_text(encoding="utf-8")
        always_on = router.split("## Always-on rules", 1)[1].split("\n## ", 1)[0]
        self.assertIn("Looking up recorded decisions", always_on)
        self.assertIn("revised_by", always_on)
        # There is no `loome` command on PATH; the rule must name a command that runs.
        cmd = "python3 -B <loome>/core/delivery-workflow/delivery.py data q"
        self.assertIn(cmd, always_on)
        self.assertTrue((REPO / "core" / "delivery-workflow" / "delivery.py").is_file())


class TestDecisionStages(DataStoreCase):
    """Lifecycle stages (prototype | dev | online), branch derivation, promotion links and q --stage."""

    def setUp(self):
        super().setUp()
        self.cli("init", db=self.a)

    def test_explicit_stage_and_query(self):
        proto = self.add(self.a, "decision", "proto rule", "--stage", "prototype",
                         "--set", "type=product")
        dev = self.add(self.a, "decision", "dev rule", "--stage", "dev", "--set", "type=technical")
        online = self.add(self.a, "decision", "online rule", "--stage", "online")
        unstaged = self.add(self.a, "decision", "legacy rule")

        self.assertEqual(proto["data"]["stage"], "prototype")
        self.assertEqual(dev["data"]["stage"], "dev")
        self.assertEqual(online["data"]["stage"], "online")
        self.assertNotIn("stage", unstaged["data"])

        # Bad stage values are rejected by argparse (usage) or model.validate (invalid).
        self.cli("add", "decision", "--title", "bad", "--stage", "staging", db=self.a, expect=2)
        err = self.cli("add", "decision", "--title", "bad", "--set", "stage=staging",
                       db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "invalid")

        for stage_val, expected in (("prototype", [proto["alias"]]),
                                    ("dev", [dev["alias"]]),
                                    ("online", [online["alias"]]),
                                    ("none", [unstaged["alias"]])):
            rows = self.cli("q", "--kind", "decision", "--stage", stage_val, db=self.a)["data"]
            self.assertEqual([r["alias"] for r in rows], expected, stage_val)

        # Combining --stage and --type works.
        rows = self.cli("q", "--kind", "decision", "--stage", "prototype", "--type", "product",
                        "--brief", db=self.a)["data"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["stage"], "prototype")
        self.assertEqual(rows[0]["type"], "product")

    def test_stage_derived_and_validated_from_branches(self):
        p = self.add(self.a, "decision", "from proto branch",
                     "--set", 'repos=["web-app:proto/demo-review"]')
        self.assertEqual(p["data"]["stage"], "prototype")

        d = self.add(self.a, "decision", "from feature branch",
                     "--set", 'repos=["web-app:feature/billing"]')
        self.assertEqual(d["data"]["stage"], "dev")

        # Dev branches starting with v<n>- must not be misclassified as online release tags.
        d_v2 = self.add(self.a, "decision", "from v2-refactor branch",
                        "--set", 'repos=["web-app:v2-refactor"]')
        self.assertEqual(d_v2["data"]["stage"], "dev")

        o = self.add(self.a, "decision", "from release branch",
                     "--set", 'repos=["web-app:release/1.2.0"]')
        self.assertEqual(o["data"]["stage"], "online")

        o_tag = self.add(self.a, "decision", "from semver tag",
                         "--set", 'repos=["web-app:v1.2.0"]')
        self.assertEqual(o_tag["data"]["stage"], "online")

        o_main = self.add(self.a, "decision", "from master branch",
                          "--set", 'scopes=["web-app@master:src/pages/**"]')
        self.assertEqual(o_main["data"]["stage"], "online")

        o_scope_branch = self.add(self.a, "decision", "from scope branch",
                                  "--set", 'scopes=["web-app:proto/demo"]')
        self.assertEqual(o_scope_branch["data"]["stage"], "prototype")

        # File paths in scopes such as proto/order.proto or release/notes.md are not branches.
        proto_file = self.add(self.a, "decision", "protobuf file scope", "--stage", "dev",
                              "--set", 'scopes=["svc:proto/order.proto","svc:release/notes.md"]')
        self.assertEqual(proto_file["data"]["stage"], "dev")

        # Malformed trailing-slash branch names are rejected.
        for bad_ref in ('repos=["web-app:proto/"]', 'repos=["web-app:release/"]',
                        'repos=["web-app:feat//x"]'):
            err = self.cli("add", "decision", "--title", "bad branch", "--set", bad_ref,
                           db=self.a, expect=1)
            self.assertEqual(err["error"]["code"], "invalid", bad_ref)

        # Release records automatically derive stage=online and reject non-online stage/branches.
        rel = self.add(self.a, "release", "v1.2.0")
        self.assertEqual(rel["data"]["stage"], "online")
        err = self.cli("add", "release", "--title", "bad rel", "--stage", "dev",
                       db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "invalid")

        # Explicit stage conflicting with branch stage is rejected.
        err = self.cli("add", "decision", "--title", "mismatch", "--stage", "dev",
                       "--set", 'repos=["web-app:proto/foo"]', db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "invalid")

        # Mixing branches from different stages in one record is rejected.
        err = self.cli("add", "decision", "--title", "mixed",
                       "--set", 'repos=["web-app:proto/foo","mobile-app:feat-course"]',
                       db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "invalid")

        # --repo and --path strip branch qualifiers.
        repo_hits = {r["alias"] for r in self.cli("q", "--repo", "web-app", db=self.a)["data"]}
        self.assertEqual(repo_hits, {p["alias"], d["alias"], d_v2["alias"], o["alias"],
                                     o_tag["alias"], o_main["alias"], o_scope_branch["alias"]})
        path_hits = [r["alias"] for r in self.cli("q", "--path", "web-app:src/pages/a.tsx",
                                                  db=self.a)["data"]]
        self.assertEqual(path_hits, [o_main["alias"]])

    def test_stage_immutable_on_decisions_and_promotion_links(self):
        # Legacy unstaged decision may be migrated once to a stage.
        legacy = self.add(self.a, "decision", "old decision")
        migrated = self.cli("update", legacy["alias"], "--stage", "dev", db=self.a)["data"]["record"]
        self.assertEqual(migrated["data"]["stage"], "dev")

        # Once staged, changing or clearing stage in place is refused.
        err = self.cli("update", legacy["alias"], "--stage", "online", db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "invalid")
        err = self.cli("update", legacy["alias"], "--set", "stage=null", db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "invalid")

        # Promotion uses a new record linked via promotes (prototype -> dev -> online).
        p = self.add(self.a, "decision", "proto rule", "--stage", "prototype",
                     "--set", 'repos=["app:proto/x"]')
        d = self.add(self.a, "decision", "dev rule", "--stage", "dev",
                     "--set", 'repos=["app:feat/x"]')
        o = self.add(self.a, "decision", "online rule", "--stage", "online",
                     "--set", 'repos=["app:main"]')
        u = self.add(self.a, "decision", "unstaged rule")

        self.cli("link", d["alias"], "promotes", p["alias"], db=self.a)
        self.cli("link", o["alias"], "promotes", d["alias"], db=self.a)

        # Invalid promotes directions/targets are rejected.
        for src, dst in ((p["alias"], d["alias"]),  # backwards
                         (d["alias"], d["alias"]),  # self
                         (d["alias"], legacy["alias"]),  # same stage (dev -> dev)
                         (d["alias"], u["alias"]),  # target unstaged
                         (u["alias"], p["alias"]),  # source unstaged
                         (d["alias"], "https://example.com/x")):  # external target
            err = self.cli("link", src, "promotes", dst, db=self.a, expect=1)
            self.assertEqual(err["error"]["code"], "invalid", (src, dst))

        # Promoted records stay queryable in their stage and carry promoted_by.
        proto_rows = self.cli("q", "--kind", "decision", "--stage", "prototype", db=self.a)["data"]
        self.assertEqual(len(proto_rows), 1)
        self.assertEqual([x["alias"] for x in proto_rows[0]["promoted_by"]], [d["alias"]])

        brief_rows = self.cli("q", "--kind", "decision", "--stage", "prototype", "--brief",
                              db=self.a)["data"]
        self.assertEqual(brief_rows[0]["promoted_by"], [{"alias": d["alias"]}])

    def test_migrate_stage_script_idempotent_on_jsonl(self):
        # Create work_items in different phases and a release, plus unstaged decisions.
        it_proto = self.add(self.a, "work_item", "proto-it", "--type", "epic", "--status", "ready",
                            "--project", "p", "--set", "phase=prototype")
        it_dev = self.add(self.a, "work_item", "dev-it", "--type", "epic", "--project", "p",
                          "--status", "in_progress")
        it_done = self.add(self.a, "work_item", "done-it", "--type", "epic", "--project", "p",
                           "--status", "released")
        rel = self.add(self.a, "release", "v1.0", "--project", "p")

        d_proto = self.add(self.a, "decision", "p-dec", "--project", "p")
        d_dev = self.add(self.a, "decision", "d-dec", "--project", "p")
        d_done = self.add(self.a, "decision", "done-dec", "--project", "p")
        d_rel = self.add(self.a, "decision", "rel-dec", "--project", "p")
        d_keep = self.add(self.a, "decision", "already-online", "--project", "p",
                          "--stage", "online")
        self.cli("link", d_proto["alias"], "applies_to", it_proto["alias"], db=self.a)
        self.cli("link", d_dev["alias"], "applies_to", it_dev["alias"], db=self.a)
        self.cli("link", d_done["alias"], "applies_to", it_done["alias"], db=self.a)
        self.cli("link", d_rel["alias"], "ships_in", rel["alias"], db=self.a)

        export_path = self.tmp / "records.loome.jsonl"
        backup_path = self.tmp / "records.loome.jsonl.bak"
        self.cli("export", "--project", "p", "--stable", "--out", export_path, db=self.a)
        orig_bytes = export_path.read_bytes()

        script = REPO / "core" / "store" / "migrate_stage.py"
        # Dry run reports counts without modifying the export or writing a backup.
        dry = subprocess.run([sys.executable, str(script), "--db", str(export_path),
                              "--project", "p", "--dry-run"],
                             capture_output=True, text=True, check=True, env=self.env)
        dry_data = json.loads(dry.stdout)["data"]
        self.assertTrue(dry_data["dry_run"])
        self.assertEqual(dry_data["updated"], 4)
        self.assertEqual(dry_data["already_staged"], 1)
        self.assertEqual(dry_data["by_stage"], {"prototype": 1, "dev": 1, "online": 2})
        self.assertEqual(export_path.read_bytes(), orig_bytes)

        # Real run writes backup before changing the export.
        real = subprocess.run([sys.executable, str(script), "--db", str(export_path),
                               "--project", "p", "--backup", str(backup_path)],
                              capture_output=True, text=True, check=True, env=self.env)
        real_data = json.loads(real.stdout)["data"]
        self.assertEqual(real_data["updated"], 4)
        self.assertEqual(backup_path.read_bytes(), orig_bytes)
        after_first = export_path.read_bytes()
        self.assertNotEqual(after_first, orig_bytes)

        # Second run is a no-op (idempotent).
        second = subprocess.run([sys.executable, str(script), "--db", str(export_path),
                                 "--project", "p"],
                                capture_output=True, text=True, check=True, env=self.env)
        second_data = json.loads(second.stdout)["data"]
        self.assertEqual(second_data["updated"], 0)
        self.assertEqual(second_data["already_staged"], 5)
        self.assertEqual(export_path.read_bytes(), after_first)

        # Verify stages via loome_data q --stage directly on the JSONL file.
        self.assertEqual(len(self.cli("q", "--kind", "decision", "--stage", "prototype",
                                      db=export_path)["data"]), 1)
        self.assertEqual(len(self.cli("q", "--kind", "decision", "--stage", "dev",
                                      db=export_path)["data"]), 1)
        self.assertEqual(len(self.cli("q", "--kind", "decision", "--stage", "online",
                                      db=export_path)["data"]), 3)
        self.assertEqual(len(self.cli("q", "--kind", "decision", "--stage", "none",
                                      db=export_path)["data"]), 0)
        self.assertEqual(self.cli("get", d_keep["alias"], db=export_path)["data"]["data"]["stage"],
                         "online")

    def test_migrate_stage_script_on_sqlite_db_and_errors(self):
        it_proto = self.add(self.a, "work_item", "proto-it", "--type", "epic", "--status", "ready",
                            "--project", "p", "--set", "phase=prototype")
        task = self.add(self.a, "work_item", "proto-task", "--type", "task", "--status", "ready",
                        "--project", "p", "--parent", it_proto["id"])
        d_task = self.add(self.a, "decision", "task-linked", "--project", "p")
        self.cli("link", d_task["alias"], "applies_to", task["alias"], db=self.a)

        script = REPO / "core" / "store" / "migrate_stage.py"
        # --backup equal to --db is rejected cleanly.
        same_err = subprocess.run([sys.executable, str(script), "--db", str(self.a),
                                   "--backup", str(self.a)],
                                  capture_output=True, text=True, env=self.env)
        self.assertEqual(same_err.returncode, 1)
        self.assertIn("--backup must not equal --db", same_err.stderr)

        # Real run on SQLite DB creates backup before writing and follows task -> parent iteration.
        bak = self.tmp / "a.db.bak"
        real = subprocess.run([sys.executable, str(script), "--db", str(self.a),
                               "--project", "p", "--backup", str(bak)],
                              capture_output=True, text=True, check=True, env=self.env)
        self.assertEqual(json.loads(real.stdout)["data"]["by_stage"]["prototype"], 1)
        self.assertTrue(bak.is_file())
        # Backup DB still has the unstaged record; live DB has stage=prototype.
        self.assertNotIn("stage", self.cli("get", d_task["alias"], db=bak)["data"]["data"])
        self.assertEqual(self.cli("get", d_task["alias"], db=self.a)["data"]["data"]["stage"],
                         "prototype")

        # Second run on SQLite DB is idempotent.
        again = subprocess.run([sys.executable, str(script), "--db", str(self.a), "--project", "p"],
                               capture_output=True, text=True, check=True, env=self.env)
        self.assertEqual(json.loads(again.stdout)["data"]["updated"], 0)

    def test_decision_candidates_and_chosen_validation(self):
        good = self.add(
            self.a, "decision", "state store for prototype", "--stage", "prototype",
            "--set", "type=technical",
            "--data", json.dumps({
                "chosen": "zustand",
                "candidates": [
                    {"name": "zustand", "comparison": "lightweight, minimal boilerplate, isolated adapter"},
                    {"name": "redux-toolkit", "comparison": "heavier setup, standard in legacy modules"},
                ],
            }),
        )
        self.assertEqual(good["data"]["chosen"], "zustand")
        self.assertEqual(len(good["data"]["candidates"]), 2)

        for bad_data in (
            {"chosen": "   "},
            {"candidates": []},
            {"candidates": ["not-an-object"]},
            {"candidates": [{"name": "a"}]},
            {"candidates": [{"comparison": "missing name"}]},
        ):
            err = self.cli("add", "decision", "--title", "bad cand", "--data", json.dumps(bad_data),
                           db=self.a, expect=1)
            self.assertEqual(err["error"]["code"], "invalid", bad_data)

    def test_check_distinguishes_locked_db_from_non_store(self):
        """WI-0f7878e7: SQLite lock/busy errors must not be misreported as 'not a loome data store'."""
        import sqlite3

        sys.path.insert(0, str(REPO / "adapters" / "sqlite" / "store"))
        import backend  # noqa: E402

        class _LockedConn:
            def execute(self, *_args, **_kwargs):
                raise sqlite3.OperationalError("database is locked")

        with self.assertRaises(backend.StoreError) as cm:
            backend._check(_LockedConn(), str(self.a))
        self.assertEqual(cm.exception.code, "busy")
        self.assertNotIn("not a loome data store", str(cm.exception).lower())

        class _OtherOpConn:
            def execute(self, *_args, **_kwargs):
                raise sqlite3.OperationalError("disk I/O error")

        with self.assertRaises(backend.StoreError) as cm2:
            backend._check(_OtherOpConn(), str(self.a))
        self.assertEqual(cm2.exception.code, "storage")
        self.assertIn("disk i/o error", str(cm2.exception).lower())
        self.assertNotIn("not a loome data store", str(cm2.exception).lower())

        # Genuine missing `meta` table still reports `not a loome data store`.
        class _NoMetaConn:
            def execute(self, *_args, **_kwargs):
                raise sqlite3.OperationalError("no such table: meta")

        with self.assertRaises(backend.StoreError) as cm3:
            backend._check(_NoMetaConn(), str(self.a))
        self.assertEqual(cm3.exception.code, "storage")
        self.assertIn("not a loome data store", str(cm3.exception).lower())

        # Non-operational DatabaseError (corrupt DB) also reports `not a loome data store`.
        class _CorruptConn:
            def execute(self, *_args, **_kwargs):
                raise sqlite3.DatabaseError("file is not a database")

        with self.assertRaises(backend.StoreError) as cm4:
            backend._check(_CorruptConn(), str(self.a))
        self.assertEqual(cm4.exception.code, "storage")
        self.assertIn("not a loome data store", str(cm4.exception).lower())


