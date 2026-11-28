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
        self.assertTrue(model.is_private(model.new_id("intake")))

    def test_validate(self):
        with self.assertRaises(model.ModelError):
            model.validate("decision", {})
        with self.assertRaises(model.ModelError):
            model.validate("task", {"title": "x", "status": "nope"})
        with self.assertRaises(model.ModelError):
            model.validate("decision", {"title": "x", "parent": model.new_id("iteration")})
        self.assertEqual(model.validate("task", {"title": "x"})["status"], "draft")


class TestRecords(DataStoreCase):
    def setUp(self):
        super().setUp()
        self.cli("init", db=self.a)

    def test_add_get_by_alias_and_prefix(self):
        rec = self.add(self.a, "decision", "use SQLite", "--set", "legacy=1.1.2/D-501")
        self.assertEqual(rec["rev"], 1)
        self.assertEqual(rec["data"]["status"], "proposed")
        for ref in (rec["id"], rec["alias"], rec["alias"].lower(), rec["id"][:12], "1.1.2/D-501"):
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

    def test_task_needs_existing_iteration(self):
        it = self.add(self.a, "iteration", "1.1.3")
        self.add(self.a, "task", "t", "--parent", it["id"])
        err = self.cli("add", "task", "--title", "t", "--parent", model.new_id("iteration"),
                       db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "invalid")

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
        it = self.add(self.a, "iteration", "1.1.3", "--project", "demo-app")
        old = self.add(self.a, "decision", "old", "--set", 'scopes=["demo-app:src/pages/**"]')
        new = self.add(self.a, "decision", "new", "--set", 'scopes=["demo-app:src/pages/mall/*.ts"]')
        self.cli("link", new["alias"], "supersedes", old["alias"], db=self.a)
        self.cli("link", new["alias"], "applies_to", it["alias"], db=self.a)
        again = self.cli("link", new["alias"], "applies_to", it["alias"], db=self.a)
        self.assertFalse(again["data"]["changed"])

        hits = self.cli("q", "--path", "demo-app:src/pages/mall/a.ts", "--fields", "alias", db=self.a)["data"]
        self.assertEqual(hits, [{"alias": new["alias"]}])
        hits = self.cli("q", "--path", "demo-app:src/pages/mall/a.ts", "--include-superseded",
                        db=self.a)["data"]
        self.assertEqual({h["alias"] for h in hits}, {new["alias"], old["alias"]})
        linked = self.cli("q", "--linked", it["alias"], "--rel", "applies_to", db=self.a)["data"]
        self.assertEqual([x["id"] for x in linked], [new["id"]])
        self.assertEqual(len(self.cli("q", "--project", "demo-app", db=self.a)["data"]), 1)
        self.assertEqual(len(self.cli("q", "--text", "NEW", db=self.a)["data"]), 1)

        self.cli("unlink", new["alias"], "supersedes", old["alias"], db=self.a)
        hits = self.cli("q", "--kind", "decision", db=self.a)["data"]
        self.assertEqual(len(hits), 2)
        err = self.cli("link", new["alias"], "Bad Rel", old["alias"], db=self.a, expect=1)
        self.assertEqual(err["error"]["code"], "invalid")

    def test_chinese_and_json_stdin(self):
        payload = json.dumps({"title": "示例商城", "body": "按课时扣费"})
        rec = self.cli("add", "decision", "--data", "-", db=self.a, stdin=payload)["data"]["record"]
        self.assertEqual(rec["data"]["title"], "示例商城")
        self.assertEqual(len(self.cli("q", "--text", "课时", db=self.a)["data"]), 1)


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

    def test_private_kinds_stay_local(self):
        note = self.add(self.a, "intake", "chat request")
        dec = self.add(self.a, "decision", "d")
        self.cli("link", dec["alias"], "led_to", note["alias"], db=self.a)
        report = self.cli("merge", self.a, db=self.b)["data"]
        self.assertEqual(report["skipped_private"], 1)
        self.assertEqual([r["kind"] for r in self.cli("q", db=self.b)["data"]], ["decision"])
        self.assertEqual(self.cli("get", dec["alias"], db=self.b)["data"]["links"]["out"], [])
        self.cli("merge", self.a, "--include-private", db=self.b)
        self.assertEqual(len(self.cli("q", db=self.b)["data"]), 2)

    def test_export_and_import_round_trip(self):
        rec = self.add(self.a, "decision", "d")
        self.cli("update", rec["alias"], "--status", "decided", db=self.a)
        it = self.add(self.a, "iteration", "1.1.3")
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

    def test_tampered_export_is_rejected(self):
        self.add(self.a, "decision", "d")
        out = self.tmp / "x.jsonl"
        self.cli("export", "--out", out, db=self.a)
        out.write_text(out.read_text(encoding="utf-8").replace('"title": "d"', '"title": "e"'),
                       encoding="utf-8")
        err = self.cli("merge", out, db=self.b, expect=1)
        self.assertIn("hash check", err["error"]["message"])
        self.assertEqual(self.cli("q", db=self.b)["data"], [])

    def test_merge_dry_run(self):
        self.add(self.b, "decision", "d")
        self.cli("merge", self.b, "--dry-run", db=self.a)
        self.assertEqual(self.cli("q", db=self.a)["data"], [])


class TestGitMergeDriver(DataStoreCase):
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
