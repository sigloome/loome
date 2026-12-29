"""Tests for WI-d384529d: multi-project filtering, brief projection, Rules v2, actor/source normalization, spawn, and query caps."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "core" / "store"))
sys.path.insert(0, str(ROOT / "core" / "delivery-workflow"))

from core.store import model as store_model  # noqa: E402
from core.store import ops as store_ops  # noqa: E402
import branches as branches_mod  # noqa: E402
import data as data_mod  # noqa: E402
import delivery as delivery_mod  # noqa: E402
import landscape as landscape_mod  # noqa: E402
import stops as stops_mod  # noqa: E402
import work_items  # noqa: E402


class FakeData:
    """Minimal in-memory Data adapter recording query calls."""

    def __init__(self, records: list[dict] | None = None):
        self.records: dict[str, dict] = {}
        self.links: list[dict] = []
        self.q_calls: list[dict] = []
        self._seq = 0
        for rec in records or []:
            self.records[rec["id"]] = rec

    def ensure(self):
        return None

    def q(self, **filters):
        self.q_calls.append(dict(filters))
        kind = filters.get("kind")
        limit = filters.get("limit", 0)
        rows = [r for r in self.records.values() if kind is None or r.get("kind") == kind]
        if limit:
            rows = rows[:limit]
        return rows

    def get(self, ref: str):
        for rec in self.records.values():
            if ref in (rec["id"], rec.get("alias")):
                return rec
        raise KeyError(ref)

    def get_many(self, refs: list[str]):
        return [self.get(r) for r in refs]

    def add(self, kind: str, data: dict, op_id: str | None = None, key: str | None = None):
        self._seq += 1
        prefix = "fb" if kind == "feedback" else "wi"
        alias_prefix = "FB" if kind == "feedback" else "WI"
        rid = f"{prefix}-{self._seq:08d}-0000-0000-0000-000000000000"
        alias = f"{alias_prefix}-{self._seq:08d}"
        rec = {"id": rid, "alias": alias, "kind": kind, "rev": 1, "data": dict(data), "links": {"in": [], "out": []}}
        self.records[rid] = rec
        return {"record": rec}

    def update(self, ref: str, data: dict, expect_rev: int | None = None, replace: bool = False):
        rec = self.get(ref)
        rec["data"] = dict(data) if replace else {**rec["data"], **data}
        rec["rev"] = rec.get("rev", 1) + 1
        return {"record": rec}

    def link(self, src: str, rel: str, dst: str):
        self.links.append({"src": src, "rel": rel, "dst": dst})
        if src in self.records:
            self.records[src].setdefault("links", {"in": [], "out": []})["out"].append({"rel": rel, "dst": dst})
        if dst in self.records:
            self.records[dst].setdefault("links", {"in": [], "out": []})["in"].append({"rel": rel, "src": src})


class SpaceRulesBriefCapsTest(unittest.TestCase):
    def test_matches_project_and_personal_space(self):
        self.assertTrue(store_model.matches_project({"project": "space-a"}, "space-a"))
        self.assertTrue(store_model.matches_project({"project": "space-b", "projects": ["space-a", "space-b"]}, "space-a"))
        self.assertFalse(store_model.matches_project({"project": "space-b"}, "space-a"))
        self.assertTrue(store_model.matches_project({"title": "unscoped"}, "space-a", allow_unscoped=True))
        self.assertFalse(store_model.matches_project({"title": "unscoped"}, "space-a", allow_unscoped=False))
        self.assertFalse(store_model.matches_project({"projects": ["space-b"]}, "space-a", allow_unscoped=True))

        validated = store_model.validate("work_item", {"title": "private note", "project": "personal", "status": "ready"})
        self.assertEqual(validated["visibility"], "private")
        with self.assertRaises(store_model.ModelError):
            store_model.validate(
                "work_item",
                {"title": "bad share", "project": "personal", "status": "ready", "visibility": "shared"},
            )

    def test_parse_repo_ref_actor_and_source_normalization(self):
        self.assertEqual(store_model.parse_repo_ref("app:proto/demo"), ("app", "proto/demo"))
        self.assertEqual(store_model.parse_repo_ref("api"), ("api", None))

        aliases = {"alice_old": "alice", "alice_mid": "alice_old"}
        self.assertEqual(store_model.normalize_actor("alice_mid", aliases), "alice")
        self.assertEqual(store_model.normalize_actor("SYSTEM:telemetry", aliases), "system:telemetry")
        self.assertEqual(store_model.normalize_actor("Agent:drift-scan", aliases), "agent:drift-scan")
        self.assertTrue(store_model.is_non_human_actor("system:telemetry"))
        self.assertTrue(store_model.is_non_human_actor("agent:bot"))
        self.assertFalse(store_model.is_non_human_actor("alice"))

        self.assertEqual(store_model.normalize_source("Self_Proposed"), "self-proposed")
        self.assertEqual(store_model.normalize_source("  TAPD "), "tapd")

    def test_rules_v2_two_layer_guardrails_and_split_conditions(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "env-rules.json"
            proj_path = Path(tmp) / "proj-rules.json"
            env_path.write_text(json.dumps({
                "schema_version": 2,
                "owner": "owner_u",
                "actor_aliases": {"owner_alias": "owner_u"},
                "rules": [
                    {
                        "id": "guard-prototype-triage",
                        "when": {"lane": ["prototype"]},
                        "then": {"action": "triage"},
                    },
                    {
                        "id": "guard-self-proposed-no-auto",
                        "when": {"source": ["self-proposed"]},
                        "then": {"action": "block_auto_start"},
                    },
                ],
            }), encoding="utf-8")
            proj_path.write_text(json.dumps({
                "schema_version": 2,
                "owner": "owner_u",
                "rules": [
                    {
                        "id": "space-repo-bug",
                        "when": {"project": ["space-a"], "repo": ["app"], "type": ["bug"]},
                        "then": {"priority": "P1", "auto_start": True},
                    },
                    {
                        "id": "owner-any",
                        "when": {"requester": ["$owner"]},
                        "then": {"auto_start": True},
                    },
                ],
            }), encoding="utf-8")
            env_rules = work_items.load_env_rules(env_path)
            rules = work_items.load_rules(proj_path, env_rules=env_rules)

            # Layer-1 triage guardrail beats permissive owner-any.
            proto_item = {
                "title": "Proto review",
                "status": "intake",
                "lane": "prototype",
                "source": "manual",
                "requester": "owner_alias",
                "history": [],
            }
            self.assertIsNone(work_items.apply_rules(proto_item, rules))
            self.assertEqual(proto_item["status"], "intake")
            self.assertEqual(proto_item["rule_match"]["action"], "triage")

            # Layer-1 block_auto_start forces auto_start=False even when owner-any matches.
            self_item = {
                "title": "Idea",
                "status": "intake",
                "source": "self_proposed",
                "requester": "owner_u",
                "history": [],
            }
            self.assertEqual(work_items.apply_rules(self_item, rules), "owner-any")
            self.assertEqual(self_item["status"], "ready")
            self.assertFalse(self_item["auto_start"])

            # v2 when.project matches actual Space and when.repo strips :branch.
            bug_item = {
                "title": "Crash",
                "status": "intake",
                "project": "space-a",
                "repos": ["app:proto/exp"],
                "type": "bug",
                "repro": "steps",
                "source": "manual",
                "requester": "someone",
                "history": [],
            }
            self.assertEqual(work_items.apply_rules(bug_item, rules), "space-repo-bug")
            self.assertEqual(bug_item["priority"], "P1")
            self.assertTrue(bug_item["auto_start"])

            # Legacy v1 rule keeps when.project -> repos semantics.
            v1_rule = {"id": "legacy-v1", "when": {"project": ["app"]}}
            self.assertTrue(work_items.rule_matches(v1_rule, {"repos": ["app:feat/x"], "project": "other"}, "owner_u", schema_version=1))
            self.assertFalse(work_items.rule_matches(v1_rule, {"repos": ["app"], "project": "other"}, "owner_u", schema_version=2))

    def test_brief_projection_alignment(self):
        rec = {
            "id": "wi-00000001-0000-0000-0000-000000000001",
            "alias": "WI-1",
            "number": "WI-1",
            "full_number": "space-a/WI-1",
            "kind": "work_item",
            "rev": 3,
            "data": {
                "title": "Align brief",
                "summary": "Long summary text",
                "status": "ready",
                "type": "improvement",
                "visibility": "shared",
                "bucket": "work",
                "project": "space-a",
                "lane": "delivery",
                "stage": "dev",
                "phase": "selected",
                "priority": "P1",
                "repos": ["loome"],
            },
        }
        ops_b = store_ops.brief(rec, clip=0)
        norm_item, _ = work_items.normalize(rec)
        wi_b = work_items.brief(norm_item)
        ls_b = landscape_mod._work_item_brief(norm_item)
        for key in ("status", "type", "visibility", "bucket", "project", "lane", "stage", "phase", "priority", "repos"):
            self.assertEqual(ops_b.get(key), wi_b.get(key), key)
            self.assertEqual(wi_b.get(key), ls_b.get(key), key)
        self.assertEqual(wi_b["id"], rec["id"])
        self.assertNotIn("id", ops_b)  # lookup brief uses number/full_number

    def test_work_items_all_stops_and_branches_no_hard_caps(self):
        rows = [
            {
                "id": f"wi-{i:08d}-0000-0000-0000-000000000000",
                "alias": f"WI-{i}",
                "kind": "work_item",
                "rev": 1,
                "data": {
                    "title": f"Item {i}",
                    "status": "ready",
                    "type": "task",
                    "project": "other" if i % 2 else "space-a",
                    "projects": ["space-a", "other"] if i == 1 else [],
                },
            }
            for i in range(2050)
        ]
        db = FakeData(rows)
        # branches._records handles > 2000 items with limit=0.
        got = branches_mod._records(db)
        self.assertEqual(len(got), 2050)
        self.assertEqual(db.q_calls[-1]["limit"], 0)

        # WorkItems.all() uses limit=0 and includes multi-project record i==1.
        wi = work_items.WorkItems(db, "space-a", None)
        matched = wi.all()
        ids = {m["_id"] for m in matched}
        self.assertIn("wi-00000001-0000-0000-0000-000000000000", ids)
        self.assertTrue(any(c.get("kind") == "work_item" and c.get("limit") == 0 for c in db.q_calls))
        self.assertTrue(any(c.get("kind") == "feedback" and c.get("limit") == 0 for c in db.q_calls))

        # stops._work_item accepts multi-project record.
        rec = stops_mod._work_item(db, "WI-1", "space-a")
        self.assertEqual(rec["id"], "wi-00000001-0000-0000-0000-000000000000")

    def test_cross_space_spawn_sanitizes_and_links_sidecar(self):
        src_rec = {
            "id": "wi-10000000-0000-0000-0000-000000000000",
            "alias": "WI-src",
            "kind": "work_item",
            "rev": 1,
            "data": {
                "title": "Secret customer issue",
                "summary": "Contains private business context",
                "status": "ready",
                "type": "improvement",
                "project": "demo-workspace",
                "requester": "owner_u",
                "ref": "chat:secret-1",
                "links": ["https://internal.example/doc"],
            },
        }
        db = FakeData([src_rec])
        wi = work_items.WorkItems(db, "demo-workspace", None)
        res = wi.spawn(
            "WI-src",
            to_space="loome",
            title="Generic harness fix",
            summary="Public-safe summary",
            repos=["loome"],
            by="owner_u",
        )
        new_id = res["spawned"]["id"]
        new_rec = db.get(new_id)
        self.assertEqual(new_rec["data"]["project"], "loome")
        self.assertEqual(new_rec["data"]["title"], "Generic harness fix")
        self.assertEqual(new_rec["data"]["summary"], "Public-safe summary")
        self.assertNotIn("private business context", json.dumps(new_rec["data"]))
        fb_rec = db.get(res["feedback_id"])
        self.assertEqual(fb_rec["kind"], "feedback")
        self.assertEqual(fb_rec["data"]["raw_context"]["raw_summary"], "Contains private business context")
        self.assertIn({"src": new_id, "rel": "derived_from", "dst": src_rec["id"]}, db.links)
        self.assertIn({"src": src_rec["id"], "rel": "depends_on", "dst": new_id}, db.links)

    def test_merge_rules_precedence_and_env_accept_ordering(self):
        env_rules = {
            "schema_version": 2,
            "owner": "env_owner",
            "actor_aliases": {"shared_alias": "env_target", "env_only": "env_user"},
            "trusted_requesters": ["env_trusted"],
            "rules": [
                {"id": "env-accept", "_layer": "env", "when": {"requester": ["$trusted_requesters"]}, "then": {"auto_start": True}},
            ],
        }
        proj_rules = {
            "schema_version": 2,
            "owner": "proj_owner",
            "actor_aliases": {"shared_alias": "proj_target", "proj_only": "proj_user"},
            "trusted_requesters": ["proj_trusted"],
            "rules": [
                {"id": "proj-triage", "_layer": "project", "when": {"lane": ["prototype"]}, "then": {"action": "triage"}},
                {"id": "proj-block", "_layer": "project", "when": {"source": ["self-proposed"]}, "then": {"action": "block_auto_start"}},
            ],
        }
        merged = work_items.merge_rules(env_rules, proj_rules)
        self.assertEqual(merged["owner"], "env_owner")
        self.assertEqual(merged["actor_aliases"]["shared_alias"], "env_target")
        self.assertEqual(merged["actor_aliases"]["proj_only"], "proj_user")
        self.assertEqual(merged["trusted_requesters"], ["env_trusted", "proj_trusted"])

        # Restrictive triage rule must beat env-layer accept rule.
        proto_item = {
            "title": "Proto", "status": "intake", "lane": "prototype",
            "source": "manual", "requester": "env_trusted", "history": [],
        }
        self.assertIsNone(work_items.apply_rules(proto_item, merged))
        self.assertEqual(proto_item["status"], "intake")
        self.assertEqual(proto_item["rule_match"]["action"], "triage")

        # Restrictive block_auto_start must beat env-layer accept rule's auto_start=True.
        self_item = {
            "title": "Self", "status": "intake", "source": "self-proposed",
            "requester": "env_trusted", "history": [],
        }
        self.assertEqual(work_items.apply_rules(self_item, merged), "env-accept")
        self.assertEqual(self_item["status"], "ready")
        self.assertFalse(self_item["auto_start"])

    def test_rule_matches_normalizes_literal_when_values(self):
        aliases = {"alice_old": "alice"}
        rule = {
            "id": "norm-when",
            "when": {"requester": ["alice_old"], "source": ["self_proposed"], "repo": ["app:feat/x"]},
        }
        item = {"requester": "alice", "source": "self-proposed", "repos": ["app:main"]}
        self.assertTrue(work_items.rule_matches(rule, item, None, aliases=aliases))

    def test_triage_guardrail_repro_without_rules_stays_in_intake(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "loome.db"
            db = data_mod.Data(db_path, no_sync=True)
            db.ensure()
            rules = {
                "schema_version": 2,
                "rules": [{"id": "g-triage", "when": {"lane": ["prototype"]}, "then": {"action": "triage"}}],
            }
            wi_with_rules = work_items.WorkItems(db, "space-a", rules)
            added = wi_with_rules.add(SimpleNamespace(
                source="manual", ref="triage-bug-1", title="Proto bug", summary="",
                type="bug", kind=None, requester="u", assignee=None, repo=["app"],
                priority=None, link=[], due=None, trigger=None, unblock_delay=None,
                received_at=None, by="u", bucket=None, visibility=None, lane=None,
                parent=None, channel_origin=None, callback=[], input_id=None,
                subject_version=None, attachment=[], derived_from=[], depends_on=[],
                blocks_release=[], warns_release=[], pre_release=[], blocks_completion=[],
                auto_start=False,
            ))
            wi_with_rules.mutate(added["id"], lambda it: it.__setitem__("lane", "prototype") or {})
            wi_with_rules.mutate(added["id"], lambda it: work_items.apply_rules(it, rules) or {})
            # Repro with rules=None must not KeyError('priority') or auto-promote.
            wi_no_rules = work_items.WorkItems(db, "space-a", None)
            repro_res = wi_no_rules.repro(SimpleNamespace(
                id=added["id"], evidence="repro steps", by="u", repo=None,
            ))
            self.assertEqual(repro_res["status"], "intake")

    def _init_cli_env(self, tmp: str, *, project: str = "space-a", env_rules: dict | None = None, proj_rules: dict | None = None):
        root = Path(tmp)
        fake_home = root / "home"
        fake_home.mkdir(parents=True, exist_ok=True)
        fake_codex = root / "codex"
        fake_codex.mkdir(parents=True, exist_ok=True)
        db_path = root / "loome.db"
        cfg_path = root / "project.json"
        env_path = root / "env-intake-rules.json"
        proj_rules_path = root / "intake-rules.json"
        if env_rules is not None:
            env_path.write_text(json.dumps(env_rules), encoding="utf-8")
        if proj_rules is not None:
            proj_rules_path.write_text(json.dumps(proj_rules), encoding="utf-8")
        cfg_data = {
            "paths": {**({"intake_rules": str(proj_rules_path)} if proj_rules is not None else {})},
            "delivery": {"project": project, "state_root": str(root / "state")},
        }
        cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
        env = {
            k: v for k, v in os.environ.items()
            if not k.startswith("LOOME_") and not k.startswith("GIT_")
        }
        env.update({
            "HOME": str(fake_home),
            "CODEX_HOME": str(fake_codex),
            "LOOME_STATE_ROOT": str(root / "state"),
        })
        if env_rules is not None:
            env["LOOME_ENV_RULES"] = str(env_path)
        return cfg_path, db_path, env

    def _run_cli(self, cfg_path: Path, db_path: Path, env: dict, *args: str) -> dict:
        cmd = [
            sys.executable, "-B", str(ROOT / "core" / "delivery-workflow" / "delivery.py"),
            "--config", str(cfg_path), "--db", str(db_path), *args, "--no-sync",
        ]
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"cmd={args} stderr={proc.stderr} stdout={proc.stdout}")
        return json.loads(proc.stdout)

    def test_cli_real_store_add_spawn_personal_start_env_rules_and_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_rules = {
                "schema_version": 2,
                "owner": "owner_u",
                "rules": [
                    {"id": "env-block-self", "when": {"source": ["self-proposed"]}, "then": {"action": "block_auto_start"}},
                ],
            }
            proj_rules = {
                "schema_version": 2,
                "owner": "owner_u",
                "rules": [
                    {"id": "owner-any", "when": {"requester": ["$owner"]}, "then": {"priority": "P1", "auto_start": True}},
                ],
            }
            cfg_path, db_path, env = self._init_cli_env(tmp, project="space-a", env_rules=env_rules, proj_rules=proj_rules)

            # 1) Non-canonical source normalized before validation & deduplicated.
            r1 = self._run_cli(
                cfg_path, db_path, env,
                "work-item", "add", "--source", "self_proposed", "--ref", "sp-1",
                "--title", "Self idea", "--summary", "Private customer context",
                "--requester", "owner_u", "--by", "owner_u",
            )
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["data"]["status"], "ready")
            db = data_mod.Data(db_path, no_sync=True)
            self.assertFalse(db.get(r1["data"]["id"])["data"]["auto_start"])
            r1_dup = self._run_cli(
                cfg_path, db_path, env,
                "work-item", "add", "--source", "self-proposed", "--ref", "sp-1",
                "--title", "Self idea dup", "--requester", "owner_u", "--by", "owner_u",
            )
            self.assertEqual(r1_dup["data"]["id"], r1["data"]["id"])

            # 2) Spawn from item that ALREADY has a private feedback sidecar preserves raw_context.
            work_items.get_or_create_feedback(db, r1["data"]["id"], "Self idea", initial={"existing_note": "keep-me"})
            s1 = self._run_cli(
                cfg_path, db_path, env,
                "work-item", "spawn", r1["data"]["id"], "--to-space", "loome",
                "--title", "Public fix", "--summary", "Sanitized", "--repo", "loome",
                "--no-depends-on", "--by", "owner_u",
            )
            self.assertTrue(s1["ok"])
            fb_rec = db.get(s1["data"]["feedback_id"])
            self.assertEqual(fb_rec["data"].get("existing_note"), "keep-me")
            self.assertEqual(fb_rec["data"]["raw_context"]["raw_summary"], "Private customer context")
            spawned_rec = db.get(s1["data"]["spawned"]["id"])
            self.assertEqual(spawned_rec["data"]["project"], "loome")
            self.assertNotIn("Private customer context", json.dumps(spawned_rec["data"]))
            # --no-depends-on means src has no depends_on -> spawned.
            src_rec = db.get(r1["data"]["id"])
            dep_dsts = [e["dst"] for e in src_rec.get("links", {}).get("out", []) if e["rel"] == "depends_on"]
            self.assertNotIn(spawned_rec["id"], dep_dsts)

            # 3) Personal space start keeps visibility='private' and passes store validation.
            p_dir = Path(tmp) / "personal"
            p_dir.mkdir(parents=True, exist_ok=True)
            p_cfg, p_db_path, p_env = self._init_cli_env(str(p_dir), project="personal", proj_rules=proj_rules)
            pr = self._run_cli(
                p_cfg, p_db_path, p_env,
                "work-item", "add", "--source", "manual", "--ref", "p-1",
                "--title", "Personal item", "--requester", "owner_u", "--by", "owner_u",
            )
            ps = self._run_cli(
                p_cfg, p_db_path, p_env,
                "work-item", "start", pr["data"]["id"], "--by", "owner_u",
            )
            self.assertEqual(ps["data"]["visibility"], "private")
            self.assertEqual(ps["data"]["status"], "in_progress")

            # 4) _default_env_rules_path() auto-discovers person_dir/intake-rules.json without LOOME_ENV_RULES.
            fake_install_local = Path(tmp) / "fake_home" / ".loome" / "local"
            person_dir = Path(tmp) / "person_env"
            person_dir.mkdir(parents=True, exist_ok=True)
            (person_dir / "intake-rules.json").write_text(json.dumps(env_rules), encoding="utf-8")
            fake_install_local.mkdir(parents=True, exist_ok=True)
            (fake_install_local / "environment.json").write_text(json.dumps({"person_dir": str(person_dir)}), encoding="utf-8")
            old_env = os.environ.get("LOOME_ENV_RULES")
            old_home = os.environ.get("HOME")
            try:
                os.environ.pop("LOOME_ENV_RULES", None)
                os.environ["HOME"] = str(Path(tmp) / "fake_home")
                discovered, required = delivery_mod._default_env_rules_path()
                self.assertEqual(discovered, person_dir / "intake-rules.json")
                self.assertFalse(required)
                # Fallback to landed ~/.loome/user/intake-rules.json when person_dir file is absent.
                (person_dir / "intake-rules.json").unlink()
                landed_user = Path(tmp) / "fake_home" / ".loome" / "user"
                landed_user.mkdir(parents=True, exist_ok=True)
                (landed_user / "intake-rules.json").write_text(json.dumps(env_rules), encoding="utf-8")
                discovered_landed, required_landed = delivery_mod._default_env_rules_path()
                self.assertEqual(discovered_landed.resolve(), (landed_user / "intake-rules.json").resolve())
                self.assertFalse(required_landed)
                # Explicit LOOME_ENV_RULES expands ~ and fails closed when missing.
                os.environ["LOOME_ENV_RULES"] = "~/nonexistent-env-rules.json"
                exp_path, exp_req = delivery_mod._default_env_rules_path()
                self.assertEqual(exp_path, Path(tmp) / "fake_home" / "nonexistent-env-rules.json")
                self.assertTrue(exp_req)
                with self.assertRaises(work_items.WorkItemError):
                    delivery_mod._load_effective_rules(Path(tmp) / "intake-rules.json")
                os.environ.pop("LOOME_ENV_RULES", None)
                loaded = delivery_mod._load_effective_rules(Path(tmp) / "intake-rules.json")
                self.assertIn("env-block-self", [r["id"] for r in loaded["rules"]])
                # Invoke lazy project() closure through autopilot_hooks.
                hooks = delivery_mod.autopilot_hooks(SimpleNamespace(config=str(cfg_path), db=str(db_path)))
                self.assertIsInstance(hooks["intake_ready"](), list)
            finally:
                if old_env is None:
                    os.environ.pop("LOOME_ENV_RULES", None)
                else:
                    os.environ["LOOME_ENV_RULES"] = old_env
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home

            # restore.PERSON_PARTS allows intake-rules.json in loome-env.
            install_dir = str(ROOT / "install")
            if install_dir not in sys.path:
                sys.path.insert(0, install_dir)
            from loome_install import restore as restore_mod
            self.assertIn("intake-rules.json", restore_mod.PERSON_PARTS)

            # Multi-project and scalar-string personal Space must reject visibility='shared'.
            with self.assertRaises(store_model.ModelError):
                store_model.validate(
                    "work_item",
                    {"title": "bad mp share", "project": "space-a", "projects": ["personal", "space-a"],
                     "status": "ready", "visibility": "shared"},
                )
            with self.assertRaises(store_model.ModelError):
                store_model.validate(
                    "work_item",
                    {"title": "bad scalar share", "projects": "personal",
                     "status": "ready", "visibility": "shared"},
                )

            # spawn() validates wtype/priority before mutating sidecar and leaks no src_space/src_ref/src_id.
            wi_cli = work_items.WorkItems(db, "space-a", None)
            pre_fb = work_items.load_feedback_for(db, r1["data"]["id"])
            with self.assertRaises(work_items.WorkItemError):
                wi_cli.spawn(r1["data"]["id"], to_space="loome", wtype="invalid_type", title="Bad")
            post_fb = work_items.load_feedback_for(db, r1["data"]["id"])
            self.assertEqual(post_fb["data"]["raw_context"], pre_fb["data"]["raw_context"])
            spawned_json = json.dumps(spawned_rec["data"])
            self.assertNotIn("space-a", spawned_json)
            self.assertNotIn(r1["data"]["id"], spawned_rec["data"]["ref"])
            self.assertNotIn(r1["data"]["id"], spawned_rec["data"]["history"][0]["reason"])

            # 5) Multi-project stops.sync_done_status updates status to done.
            mp = db.add("work_item", {
                "title": "Multi-project task", "status": "in_progress", "type": "task",
                "project": "space-b", "projects": ["space-a", "space-b"], "visibility": "shared",
            })["record"]
            self.assertTrue(stops_mod.sync_done_status(db, mp["id"], project="space-a"))
            self.assertEqual(db.get(mp["id"])["data"]["status"], "done")

    def test_doctor_accepts_rules_v2_and_validate_rejects_falsy_non_dict_then(self):
        install_dir = str(ROOT / "install")
        if install_dir not in sys.path:
            sys.path.insert(0, install_dir)
        from loome_install import doctor as doctor_mod
        from loome_install.common import Scope

        example_path = ROOT / "core" / "delivery-workflow" / "config" / "intake-rules.example.json"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / ".loome" / "config"
            cfg_dir.mkdir(parents=True)
            cfg_path = cfg_dir / "project.json"
            cfg_path.write_text(json.dumps({
                "paths": {"intake_rules": str(example_path)},
                "delivery": {"project": "space-a", "roles": {"owner": "alice"}},
            }), encoding="utf-8")
            scope = Scope(kind="repo", host=root, root=root)
            problems, _warnings = doctor_mod.workflow_checks(scope)
            self.assertFalse(
                [p for p in problems if "schema_version" in p or "unknown condition" in p or "actor_aliases" in p or "invalid action" in p],
                f"unexpected doctor problems for intake-rules.example.json: {problems}",
            )

            # Invalid action and actor_aliases are flagged by doctor.
            bad_rules = root / "bad-v2.json"
            bad_rules.write_text(json.dumps({
                "schema_version": 2,
                "owner": "alice",
                "actor_aliases": {"": "alice"},
                "rules": [{"id": "bad", "when": {"lane": ["prototype"]}, "then": {"action": "explode"}}],
            }), encoding="utf-8")
            cfg_path.write_text(json.dumps({
                "paths": {"intake_rules": str(bad_rules)},
                "delivery": {"project": "space-a", "roles": {"owner": "alice"}},
            }), encoding="utf-8")
            bad_problems, _ = doctor_mod.workflow_checks(scope)
            self.assertTrue(any("actor_aliases" in p for p in bad_problems), bad_problems)
            self.assertTrue(any("invalid action" in p for p in bad_problems), bad_problems)

            # _validate_rule_list accepts `"then": null` cleanly (apply_rules handles it), rejects falsy non-dict.
            null_then = root / "null-then.json"
            null_then.write_text(json.dumps({
                "schema_version": 2,
                "owner": "alice",
                "rules": [{"id": "n", "when": {"requester": ["alice"]}, "then": None}],
            }), encoding="utf-8")
            loaded = work_items.load_rules(null_then)
            item = {"title": "T", "status": "intake", "requester": "alice", "history": []}
            self.assertEqual(work_items.apply_rules(item, loaded), "n")
            for bad_then in ([], "", 0, False):
                p = root / "bad-then.json"
                p.write_text(json.dumps({
                    "schema_version": 2,
                    "owner": "alice",
                    "rules": [{"id": "b", "when": {"requester": ["alice"]}, "then": bad_then}],
                }), encoding="utf-8")
                with self.assertRaises(work_items.WorkItemError):
                    work_items.load_rules(p)


if __name__ == "__main__":
    unittest.main()
