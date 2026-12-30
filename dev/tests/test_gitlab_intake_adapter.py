"""Tests for the GitLab intake adapter and generic intake collection (IT-9e9e29f8 AC1, IT-743523ec)."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
WORKFLOW_DIR = REPO / "core" / "delivery-workflow"
DATA_CLI = REPO / "core" / "store" / "loome_data.py"
LOOME_CLI = REPO / "install" / "loome.py"
HOST_HOME_VARS = ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "ANTIGRAVITY_HOME", "ANTIGRAVITY_CLI_HOME")

for _p in (str(REPO), str(WORKFLOW_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import autopilot  # noqa: E402
import callbacks as callbacks_mod  # noqa: E402
import data as data_mod  # noqa: E402
import work_items as work_items_mod  # noqa: E402
from core.workflow import autopilot_config  # noqa: E402


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_gitlab_collect():
    path = REPO / "adapters" / "gitlab" / "intake" / "collect.py"
    spec = importlib.util.spec_from_file_location("loome_test_gitlab_collect", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeAdmissionReader:
    def read(self):
        gib = 1024 ** 3
        return {
            "disk_free": 500 * gib,
            "disk_total": 1000 * gib,
            "compressed": 0,
            "ram": 32 * gib,
            "swap_used": 0,
            "pressure": "normal",
        }

    def boot_time(self):
        return "boot-1"


class GitLabIntakeAdapterTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-gitlab-intake-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state_root = self.tmp / "state"
        self.state_root.mkdir()
        self.env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("LOOME_", "GIT_")) and k not in HOST_HOME_VARS
        }
        self.env.update(
            HOME=str(self.home),
            GIT_CONFIG_NOSYSTEM="1",
            PYTHONDONTWRITEBYTECODE="1",
            LOOME_DATA_DB=str(self.tmp / "data.db"),
            LOOME_DATA_CLI=str(DATA_CLI),
            LOOME_STATE_ROOT=str(self.state_root),
        )
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, env=self.env, check=True)
        write_json(
            self.repo / "project" / "delivery" / "intake-rules.json",
            {
                "schema_version": 1,
                "owner": "alice",
                "default_priority": "P2",
                "rules": [],
            },
        )
        write_json(
            self.repo / ".loome" / "config" / "project.json",
            {
                "paths": {
                    "intake_rules": "project/delivery/intake-rules.json",
                    "intake_guide": "project/delivery/intake.md",
                    "requirements": "local/requirements",
                },
                "delivery": {
                    "project": "demo",
                    "entrypoints": {
                        "requirements": {"skill": "requirements-management", "provider": "local"},
                        "development": {"skill": "development-workflow", "method": "plain"},
                    },
                },
            },
        )

    def run_delivery(self, *args: str, script: Path = DELIVERY, env_override: dict | None = None) -> dict:
        env = dict(self.env)
        if env_override:
            env.update(env_override)
        proc = subprocess.run(
            [sys.executable, "-B", str(script), *args],
            cwd=self.repo,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, f"{args} failed:\n{proc.stdout}\n{proc.stderr}")
        envelope = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(envelope["ok"], envelope)
        return envelope

    def _install_fake_glab(self, pages_by_num: dict[int, tuple[int, str, str]]) -> Path:
        """Install a stub `glab` script into a temp bin dir and return that bin dir."""
        bin_dir = self.tmp / "fake-bin"
        bin_dir.mkdir(exist_ok=True)
        fixtures_path = self.tmp / "fake-glab-pages.json"
        fixtures_path.write_text(
            json.dumps({str(k): list(v) for k, v in pages_by_num.items()}),
            encoding="utf-8",
        )
        glab_path = bin_dir / "glab"
        glab_path.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, re, sys\n"
            f"fixtures = json.loads(open({str(fixtures_path)!r}, encoding='utf-8').read())\n"
            "assert os.environ.get('GLAB_CHECK_UPDATE') == 'false'\n"
            "assert os.environ.get('GLAB_SEND_TELEMETRY') == 'false'\n"
            "endpoint = sys.argv[2] if len(sys.argv) > 2 else ''\n"
            "m = re.search(r'(?:^|&)page=(\\d+)', endpoint)\n"
            "page = m.group(1) if m else '1'\n"
            "rc, out, err = fixtures.get(page, [0, '[]', ''])\n"
            "if out: sys.stdout.write(out)\n"
            "if err: sys.stderr.write(err)\n"
            "sys.exit(rc)\n",
            encoding="utf-8",
        )
        os.chmod(glab_path, os.stat(glab_path).st_mode | stat.S_IXUSR)
        return bin_dir

    def test_config_discovers_gitlab_source(self) -> None:
        cfg = self.run_delivery("config")["data"]
        self.assertIn("gitlab", cfg["sources"])

    def test_intake_add_gitlab_stays_new_and_dedups(self) -> None:
        first = self.run_delivery(
            "work-item", "add",
            "--source", "gitlab",
            "--ref", "group/proj#209",
            "--title", "Fix login redirect",
            "--requester", "bob",
            "--assignee", "alice",
            "--type", "bug",
            "--priority", "P1",
            "--received-at", "2026-12-20T09:00:00Z",
        )["data"]
        self.assertEqual(first["status"], "intake")

        repeat = self.run_delivery(
            "work-item", "add",
            "--source", "gitlab",
            "--ref", "group/proj#209",
            "--title", "Fix login redirect",
            "--summary", "seen again",
        )["data"]
        self.assertEqual(repeat["id"], first["id"])
        self.assertTrue(repeat["duplicate_ref"])

        items = self.run_delivery("work-item", "list", "--source", "gitlab")["data"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["ref"], "group/proj#209")

    def test_user_install_copies_gitlab_adapter(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", str(LOOME_CLI), "install", "--user"],
            cwd=REPO,
            env=self.env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        installed_adapter = self.home / ".loome" / "adapters" / "gitlab"
        self.assertTrue((installed_adapter / "README.md").is_file())
        channel_path = installed_adapter / "intake" / "channel.json"
        self.assertTrue(channel_path.is_file())
        channel_data = json.loads(channel_path.read_text(encoding="utf-8"))
        self.assertEqual(channel_data, {
            "source": "gitlab",
            "collector": "collect.py",
            "default_rules": [],
            "callback_hooks": "intake/hooks.py",
            "callback_handler": "callback/handler.py",
        })
        self.assertTrue((installed_adapter / "intake" / "collect.py").is_file())
        self.assertTrue((installed_adapter / "intake" / "hooks.py").is_file())
        self.assertTrue((installed_adapter / "intake" / "README.md").is_file())

        installed_delivery = self.home / ".loome" / "core" / "delivery-workflow" / "delivery.py"
        cfg = self.run_delivery("config", script=installed_delivery)["data"]
        self.assertIn("gitlab", cfg["sources"])

    def test_core_stays_tool_agnostic(self) -> None:
        """[IT-743523ec] AC1: core/ files name zero specific issue tracker or CLI tools."""
        strict_core_files = [
            REPO / "core" / "delivery-workflow" / "callbacks.py",
            REPO / "core" / "delivery-workflow" / "work_items.py",
            REPO / "core" / "delivery-workflow" / "autopilot.py",
            REPO / "core" / "workflow" / "autopilot_config.py",
        ]
        forbidden = re.compile(r"\b(gitlab|glab|ext-suite|tapd)\b", re.I)
        for path in strict_core_files:
            hits = forbidden.findall(path.read_text(encoding="utf-8"))
            self.assertEqual(hits, [], f"{path.relative_to(REPO)} must stay platform-agnostic: {hits}")

        delivery_text = (REPO / "core" / "delivery-workflow" / "delivery.py").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"\b(gitlab|ext-suite|tapd)\b", delivery_text, re.I), [])
        glab_lines = [ln for ln in delivery_text.splitlines() if re.search(r"\bglab\b", ln, re.I)]
        self.assertEqual(len(glab_lines), 1, glab_lines)
        self.assertIn("feedback draft", glab_lines[0])

    def test_collect_py_mapping_pagination_and_env(self) -> None:
        """[IT-743523ec] AC2: collect.py maps fields/labels/refs, paginates, and sets glab env flags."""
        collect_mod = load_gitlab_collect()
        calls: list[tuple[list[str], dict]] = []
        long_desc = "  " + ("x" * 600) + "  "

        page1 = [
            {
                "title": "Crash on export",
                "description": long_desc,
                "labels": ["Bug", "优先级：紧急"],
                "author": {"username": "pm_zhang"},
                "assignees": [{"username": "alice"}],
                "references": {"full": "group/proj#101"},
                "web_url": "https://gitlab.example.com/group/proj/-/issues/101",
                "created_at": "2026-12-20T09:00:00Z",
                "due_date": "2026-12-25",
            },
            {
                "title": "Speed up dashboard",
                "description": "   ",
                "labels": ["enhancement", "high"],
                "author": {"username": "pm_li"},
                "assignees": [{"username": "alice"}],
                "references": {"full": "#102"},
                "web_url": "https://gitlab.example.com/group/sub/proj/-/issues/102",
                "created_at": "2026-12-21T10:00:00Z",
                "due_date": None,
            },
        ]
        page2 = [
            {
                "title": "Add CSV column",
                "description": "Include email column.",
                "labels": ["优先级：中"],
                "author": {"username": "pm_wang"},
                "assignees": [{"username": "bob"}, {"username": "alice"}],
                "references": {"full": "group/proj#103"},
                "web_url": "https://gitlab.example.com/group/proj/-/issues/103",
                "created_at": "2026-12-21T11:00:00Z",
                "due_date": "",
            },
            {
                "title": "Assigned to someone else",
                "description": "Should be ignored because alice is not in assignees",
                "labels": ["low"],
                "author": {"username": "pm_wang"},
                "assignees": [{"username": "bob"}],
                "references": {"full": "group/proj#104"},
                "web_url": "https://gitlab.example.com/group/proj/-/issues/104",
                "created_at": "2026-12-21T12:00:00Z",
            },
        ]

        def fake_runner(cmd, **kwargs):
            calls.append((cmd, kwargs))
            endpoint = cmd[2]
            if endpoint.endswith("&page=1"):
                return subprocess.CompletedProcess(cmd, 0, json.dumps(page1), "")
            if endpoint.endswith("&page=2"):
                return subprocess.CompletedProcess(cmd, 0, json.dumps(page2), "")
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        res = collect_mod.collect("alice", per_page=2, max_pages=5, runner=fake_runner)
        self.assertEqual(res["pages"], 3)
        self.assertEqual(len(calls), 3)
        for cmd, kwargs in calls:
            self.assertEqual(cmd[:2], ["glab", "api"])
            self.assertIn("assignee_username=alice&scope=all&state=opened&per_page=2", cmd[2])
            self.assertEqual(kwargs["env"]["GLAB_CHECK_UPDATE"], "false")
            self.assertEqual(kwargs["env"]["GLAB_SEND_TELEMETRY"], "false")
            self.assertEqual(kwargs["env"]["GLAB_DEBUG_HTTP"], "false")

        items = res["items"]
        self.assertEqual(len(items), 3)

        self.assertEqual(items[0]["source"], "gitlab")
        self.assertEqual(items[0]["ref"], "group/proj#101")
        self.assertEqual(items[0]["kind"], "bug")
        self.assertEqual(items[0]["priority"], "P0")
        self.assertEqual(items[0]["requester"], "pm_zhang")
        self.assertEqual(items[0]["assignee"], "alice")
        self.assertEqual(items[0]["due"], "2026-12-25")
        self.assertEqual(items[0]["received_at"], "2026-12-20T09:00:00Z")
        self.assertEqual(items[0]["links"], ["https://gitlab.example.com/group/proj/-/issues/101"])
        self.assertLessEqual(len(items[0]["summary"]), collect_mod.MAX_SUMMARY_CHARS)
        self.assertTrue(items[0]["summary"].endswith("…"))

        # Short #102 ref resolves via hooks.parse_issue_ref fallback to web_url.
        self.assertEqual(items[1]["ref"], "group/sub/proj#102")
        self.assertEqual(items[1]["kind"], "improvement")
        self.assertEqual(items[1]["priority"], "P1")
        self.assertNotIn("summary", items[1])
        self.assertNotIn("due", items[1])

        self.assertEqual(items[2]["ref"], "group/proj#103")
        self.assertEqual(items[2]["kind"], "feature")
        self.assertEqual(items[2]["priority"], "P2")
        self.assertNotIn("due", items[2])

        # Verify page cap stops pagination even if every page is full.
        full_page = [
            {
                "title": "Paged item",
                "assignees": [{"username": "alice"}],
                "references": {"full": "group/proj#1"},
                "created_at": "2026-12-20T09:00:00Z",
            }
        ]
        cap_calls = 0

        def cap_runner(cmd, **kwargs):
            nonlocal cap_calls
            cap_calls += 1
            return subprocess.CompletedProcess(cmd, 0, json.dumps(full_page), "")

        capped = collect_mod.collect("alice", per_page=1, max_pages=3, runner=cap_runner)
        self.assertEqual(cap_calls, 3)
        self.assertEqual(capped["pages"], 3)

    def test_collect_py_handles_missing_unauth_and_bad_glab(self) -> None:
        """[IT-743523ec] AC2: missing, unauthenticated, failing, or malformed glab returns clean non-fatal skips."""
        collect_mod = load_gitlab_collect()

        res_missing = collect_mod.collect("alice", runner=mock.Mock(side_effect=FileNotFoundError("no glab")))
        self.assertEqual(res_missing["items"], [])
        self.assertEqual(res_missing["skipped"], "glab_unavailable")
        self.assertIn("warning", res_missing)

        res_unauth = collect_mod.collect(
            "alice",
            runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "401 Unauthorized: run glab auth login"),
        )
        self.assertEqual(res_unauth["items"], [])
        self.assertEqual(res_unauth["skipped"], "glab_unauthenticated")
        self.assertIn("warning", res_unauth)

        res_err = collect_mod.collect(
            "alice",
            runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 2, "", "connection reset by peer"),
        )
        self.assertEqual(res_err["items"], [])
        self.assertEqual(res_err["skipped"], "glab_error")

        # Narrowed auth classification: non-auth "token" / "4010" errors stay glab_error.
        for non_auth_msg in ("unexpected token '<' in JSON", "HTTP 4010 upstream gateway error"):
            res_non_auth = collect_mod.collect(
                "alice",
                runner=lambda cmd, msg=non_auth_msg, **kw: subprocess.CompletedProcess(cmd, 1, "", msg),
            )
            self.assertEqual(res_non_auth["skipped"], "glab_error", non_auth_msg)

        for auth_msg in ("invalid token provided", "HTTP 401 Unauthorized", "no token found"):
            res_auth = collect_mod.collect(
                "alice",
                runner=lambda cmd, msg=auth_msg, **kw: subprocess.CompletedProcess(cmd, 1, "", msg),
            )
            self.assertEqual(res_auth["skipped"], "glab_unauthenticated", auth_msg)

        res_bad_json = collect_mod.collect(
            "alice",
            runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "{not-json", ""),
        )
        self.assertEqual(res_bad_json["items"], [])
        self.assertEqual(res_bad_json["skipped"], "glab_invalid_response")

        res_obj_json = collect_mod.collect(
            "alice",
            runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, '{"message": "404 Not found"}', ""),
        )
        self.assertEqual(res_obj_json["items"], [])
        self.assertEqual(res_obj_json["skipped"], "glab_invalid_response")

    def test_generic_discovery_and_path_traversal_guard(self) -> None:
        """[IT-743523ec] AC1: generic discovery via channel.json blocks path traversal and symlinks."""
        fake_root = self.tmp / "fake-loome"
        outside = self.tmp / "outside.py"
        marker = self.tmp / "pwned.txt"
        outside.write_text(
            f"def collect(owner):\n    open({str(marker)!r}, 'w').write('ran')\n    return {{'items': []}}\n",
            encoding="utf-8",
        )

        # 1. Path traversal with ..
        write_json(fake_root / "adapters" / "trav" / "intake" / "channel.json", {
            "source": "trav",
            "collector": "../../../outside.py",
        })
        # 2. Absolute path
        write_json(fake_root / "adapters" / "abs" / "intake" / "channel.json", {
            "source": "abs",
            "collector": str(outside),
        })
        # 3. Symlink escape inside intake/
        sym_intake = fake_root / "adapters" / "sym" / "intake"
        sym_intake.mkdir(parents=True)
        (sym_intake / "link.py").symlink_to(outside)
        write_json(sym_intake / "channel.json", {"source": "sym", "collector": "link.py"})
        # 4. Valid nested collector inside intake/
        good_intake = fake_root / "adapters" / "good" / "intake"
        (good_intake / "sub").mkdir(parents=True)
        (good_intake / "sub" / "pull.py").write_text(
            "def collect(owner):\n    return {'items': [{'ref': 'x/y#1', 'title': 'From good', 'assignee': owner}]}\n",
            encoding="utf-8",
        )
        write_json(good_intake / "channel.json", {"source": "good", "collector": "sub/pull.py"})

        collectors, warnings = work_items_mod.discover_collectors(loome_root=fake_root)
        self.assertEqual(list(collectors), ["good"])
        self.assertEqual(len(warnings), 3)
        self.assertFalse(marker.exists())

        with self.assertRaises(callbacks_mod.CallbackError):
            callbacks_mod.resolve_intake_collector_path("trav", "../../../outside.py", loome_root=fake_root)
        with self.assertRaises(callbacks_mod.CallbackError):
            callbacks_mod.resolve_intake_collector_path("abs", str(outside), loome_root=fake_root)
        with self.assertRaises(callbacks_mod.CallbackError):
            callbacks_mod.resolve_intake_collector_path("sym", "link.py", loome_root=fake_root)

        mod = callbacks_mod.load_intake_collector("good", "sub/pull.py", loome_root=fake_root)
        self.assertEqual(mod.collect("alice")["items"][0]["ref"], "x/y#1")
        self.assertFalse(marker.exists())

    def test_delivery_intake_collect_dry_run_dedupe_and_callbacks(self) -> None:
        """[IT-743523ec] AC2+AC3: `delivery.py intake collect` supports --dry-run, adds new items, dedupes repeats, and attaches callbacks."""
        issue = {
            "title": "Export timeout on large filter",
            "description": "Times out when exporting >10k rows.",
            "labels": ["bug", "优先级：高"],
            "author": {"username": "pm_chen"},
            "assignees": [{"username": "alice"}],
            "references": {"full": "group/proj#77"},
            "web_url": "https://gitlab.example.com/group/proj/-/issues/77",
            "created_at": "2026-12-20T08:00:00Z",
            "due_date": "2026-12-28",
        }
        bin_dir = self._install_fake_glab({1: (0, json.dumps([issue]), "")})
        env_with_glab = {"PATH": f"{bin_dir}:{self.env.get('PATH', os.environ.get('PATH', ''))}"}

        dry = self.run_delivery(
            "work-item", "collect", "--source", "gitlab", "--dry-run", "--no-sync",
            env_override=env_with_glab,
        )["data"]
        self.assertTrue(dry["dry_run"])
        self.assertEqual((dry["collected"], dry["added"], dry["deduped"]), (1, 1, 0))
        self.assertEqual(dry["items"][0]["action"], "add")
        self.assertEqual(self.run_delivery("work-item", "list", "--source", "gitlab")["data"], [])

        real = self.run_delivery(
            "work-item", "collect", "--source", "gitlab", "--no-sync",
            env_override=env_with_glab,
        )["data"]
        self.assertFalse(real["dry_run"])
        self.assertEqual((real["collected"], real["added"], real["deduped"]), (1, 1, 0))
        self.assertEqual(real["items"][0]["status"], "intake")
        self.assertEqual(self.run_delivery("handoff", "list")["data"], [])

        shown = self.run_delivery("work-item", "show", real["items"][0]["id"])["data"]
        self.assertEqual(shown["source"], "gitlab")
        self.assertEqual(shown["ref"], "group/proj#77")
        self.assertEqual(shown["type"], "bug")
        self.assertEqual(shown["priority"], "P1")
        self.assertTrue(shown["due"].startswith("2026-12-28T23:59:59"), shown["due"])
        self.assertEqual([cb["id"] for cb in shown["callbacks"]], ["cb-gitlab-completion"])

        # Repeated collection deduplicates without creating a second item.
        repeat = self.run_delivery(
            "work-item", "collect", "--source", "gitlab", "--no-sync",
            env_override=env_with_glab,
        )["data"]
        self.assertEqual((repeat["collected"], repeat["added"], repeat["deduped"]), (1, 0, 1))
        self.assertTrue(repeat["items"][0]["duplicate_ref"])
        self.assertEqual(len(self.run_delivery("work-item", "list", "--source", "gitlab")["data"]), 1)

        # Unknown --source fails cleanly with usage error.
        bad = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), "work-item", "collect", "--source", "nonexistent", "--no-sync"],
            cwd=self.repo,
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(bad.returncode, 2)

    def test_delivery_autopilot_hooks_wires_intake_collect(self) -> None:
        """[IT-743523ec] AC3: delivery.autopilot_hooks includes intake_collect and records collected items."""
        import delivery as delivery_mod

        issue = {
            "title": "Hooked issue from tick",
            "labels": ["enhancement", "low"],
            "author": {"username": "pm_xu"},
            "assignees": [{"username": "alice"}],
            "references": {"full": "group/proj#88"},
            "web_url": "https://gitlab.example.com/group/proj/-/issues/88",
            "created_at": "2026-12-21T08:00:00Z",
        }
        bin_dir = self._install_fake_glab({1: (0, json.dumps([issue]), "")})
        cfg_file = self.state_root / "config" / "autopilot.json"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(json.dumps({"enabled": True}), encoding="utf-8")

        hooks = delivery_mod.autopilot_hooks(SimpleNamespace(
            config=str(self.repo / ".loome" / "config" / "project.json"),
            db=str(self.tmp / "data.db"),
        ))
        self.assertIn("intake_collect", hooks)
        self.assertEqual(hooks["intake_collect"].project_key, "demo")

        with mock.patch.dict(os.environ, {
            **self.env,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        }, clear=True):
            out = autopilot.tick(
                self.state_root,
                reader=FakeAdmissionReader(),
                intake_collect=hooks["intake_collect"],
            )
        self.assertEqual(out["errors"], [])
        self.assertEqual(out["intake_collect"]["added"], 1)
        items = self.run_delivery("work-item", "list", "--source", "gitlab")["data"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["ref"], "group/proj#88")
        self.assertEqual(items[0]["type"], "improvement")
        self.assertEqual(items[0]["priority"], "P3")

    def test_delivery_intake_collect_skips_cleanly_without_owner(self) -> None:
        """[IT-743523ec] AC3: missing owner in intake-rules.json skips cleanly with a warning."""
        write_json(
            self.repo / "project" / "delivery" / "intake-rules.json",
            {"schema_version": 1, "default_priority": "P2", "rules": []},
        )
        env = self.run_delivery("work-item", "collect", "--no-sync")
        self.assertEqual(env["data"]["skipped"], "no_owner")
        self.assertEqual(env["data"]["collected"], 0)
        self.assertTrue(any("owner" in w for w in env["warnings"]))

    def test_autopilot_tick_periodic_collection_cooldown_and_isolation(self) -> None:
        """[IT-743523ec] AC3+AC4: autopilot.tick runs collection, enforces cooldown, persists state, and isolates failures."""
        reader = FakeAdmissionReader()
        cfg_file = self.state_root / "config" / "autopilot.json"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            json.dumps({"enabled": True, "intake_collect_interval_seconds": 600}),
            encoding="utf-8",
        )
        t0 = dt.datetime(2026, 12, 22, 8, 0, tzinfo=dt.timezone.utc)
        calls: list[dt.datetime] = []

        def fake_collect():
            calls.append(t0)
            return {
                "collected": 2,
                "added": 1,
                "deduped": 1,
                "sources": [{"source": "gitlab", "collected": 2, "added": 1, "deduped": 1}],
                "warnings": [],
            }

        fake_collect.project_key = "demo"

        with mock.patch.dict(os.environ, self.env, clear=True):
            out1 = autopilot.tick(self.state_root, now=t0, reader=reader, intake_collect=fake_collect)
            self.assertEqual(len(calls), 1)
            self.assertEqual(out1["errors"], [])
            self.assertEqual(out1["intake_collect"]["added"], 1)

            state_file = self.state_root / "autopilot" / "intake-collect.json"
            self.assertTrue(state_file.is_file())
            saved = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["projects"]["demo"]["last_run_at"], "2026-12-22T08:00:00Z")
            self.assertEqual(saved["projects"]["demo"]["sources"]["gitlab"]["last_run_at"], "2026-12-22T08:00:00Z")

            # Within 600s cooldown: skipped without invoking collector.
            out2 = autopilot.tick(
                self.state_root, now=t0 + dt.timedelta(seconds=300), reader=reader, intake_collect=fake_collect,
            )
            self.assertEqual(len(calls), 1)
            self.assertIsNone(out2["intake_collect"])

            # After cooldown expires: runs again.
            out3 = autopilot.tick(
                self.state_root, now=t0 + dt.timedelta(seconds=601), reader=reader, intake_collect=fake_collect,
            )
            self.assertEqual(len(calls), 2)
            self.assertEqual(out3["intake_collect"]["collected"], 2)

            # Interval 0 disables cooldown (runs every tick).
            cfg_file.write_text(
                json.dumps({"enabled": True, "intake_collect_interval_seconds": 0}),
                encoding="utf-8",
            )
            autopilot.tick(self.state_root, now=t0 + dt.timedelta(seconds=602), reader=reader, intake_collect=fake_collect)
            autopilot.tick(self.state_root, now=t0 + dt.timedelta(seconds=603), reader=reader, intake_collect=fake_collect)
            self.assertEqual(len(calls), 4)

            # Disabled in config: skips even with interval 0.
            cfg_file.write_text(
                json.dumps({"enabled": True, "intake_collect_enabled": False, "intake_collect_interval_seconds": 0}),
                encoding="utf-8",
            )
            autopilot.tick(self.state_root, now=t0 + dt.timedelta(seconds=604), reader=reader, intake_collect=fake_collect)
            self.assertEqual(len(calls), 4)

            # Exception isolation: failing collector records a warning and never fails the tick.
            cfg_file.write_text(
                json.dumps({"enabled": True, "intake_collect_interval_seconds": 0}),
                encoding="utf-8",
            )

            def boom():
                raise RuntimeError("network hiccup")

            boom.project_key = "demo"
            out_err = autopilot.tick(self.state_root, now=t0 + dt.timedelta(seconds=700), reader=reader, intake_collect=boom)
            self.assertEqual(out_err["errors"], [])
            self.assertTrue(any("network hiccup" in w for w in out_err["warnings"]), out_err["warnings"])

            # Non-fatal skip warning is surfaced in out["warnings"].
            def skipped_collect():
                return {
                    "collected": 0,
                    "added": 0,
                    "deduped": 0,
                    "sources": [{"source": "gitlab", "collected": 0, "added": 0, "deduped": 0,
                                 "skipped": "glab_unauthenticated", "warning": "not logged in"}],
                    "warnings": ["gitlab: not logged in"],
                }

            skipped_collect.project_key = "demo"
            out_skip = autopilot.tick(
                self.state_root, now=t0 + dt.timedelta(seconds=800), reader=reader, intake_collect=skipped_collect,
            )
            self.assertEqual(out_skip["errors"], [])
            self.assertTrue(any("not logged in" in w for w in out_skip["warnings"]), out_skip["warnings"])

        # Invalid autopilot config values are rejected.
        for bad_cfg in (
            {"intake_collect_enabled": "yes"},
            {"intake_collect_interval_seconds": -5},
            {"intake_collect_interval_seconds": True},
            {"intake_collect_interval_seconds": "600"},
        ):
            cfg_file.write_text(json.dumps(bad_cfg), encoding="utf-8")
            with self.assertRaises(autopilot_config.AutopilotConfigError):
                autopilot_config.load(self.state_root)

    def test_repeated_collect_is_no_op_preserving_rev_seen_prep_and_skipping_sync(self) -> None:
        """[IT-743523ec] MF-1: repeated collect() does not mutate rev/seen/prep and skips intake_sync.after_write."""
        import delivery as delivery_mod
        import work_item_sync

        issue = {
            "title": "Idempotent issue",
            "description": "Preserve prep freshness on repeat collect.",
            "labels": ["bug", "P1"],
            "author": {"username": "pm_chen"},
            "assignees": [{"username": "alice"}],
            "references": {"full": "group/proj#301"},
            "web_url": "https://gitlab.example.com/group/proj/-/issues/301",
            "created_at": "2026-12-20T08:00:00Z",
        }
        bin_dir = self._install_fake_glab({1: (0, json.dumps([issue]), "")})
        env_with_glab = {"PATH": f"{bin_dir}:{self.env.get('PATH', os.environ.get('PATH', ''))}"}

        # 1. First collect adds the item.
        first = self.run_delivery(
            "work-item", "collect", "--source", "gitlab", "--no-sync",
            env_override=env_with_glab,
        )["data"]
        self.assertEqual((first["added"], first["deduped"]), (1, 0))
        item_id = first["items"][0]["id"]

        # 2. Record a prep on the item so prep_state becomes "fresh".
        prep_file = self.tmp / "prep.json"
        prep_file.write_text(json.dumps({
            "type": "bug",
            "summary": "Repro notes",
            "digest": {"decision": "accept", "priority": "P1", "reason": "Confirmed"},
        }), encoding="utf-8")
        self.run_delivery("work-item", "prep-record", item_id, "--data", f"@{prep_file}", "--by", "agent")
        before = self.run_delivery("work-item", "show", item_id)["data"]
        self.assertEqual(before["prep_state"], "fresh")
        before_rev = before["rev"]
        self.assertEqual(before.get("seen", []), [])

        # 3. Repeated collect (and duplicate item within the same batch) must NOT mutate the record or call after_write.
        with mock.patch.dict(os.environ, {
            **self.env,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        }, clear=True), mock.patch.object(work_item_sync, "pull_if_stale", return_value=(False, [])), \
                mock.patch.object(work_item_sync, "after_write") as after_write_mock:
            args = delivery_mod.build_parser().parse_args([
                "--config", str(self.repo / ".loome" / "config" / "project.json"),
                "--db", str(self.tmp / "data.db"),
                "work-item", "collect", "--source", "gitlab",
            ])
            repeat_res, _warn = delivery_mod.run(args)
        self.assertEqual((repeat_res["added"], repeat_res["deduped"]), (0, 1))
        self.assertTrue(repeat_res["items"][0]["duplicate_ref"])
        self.assertEqual(after_write_mock.call_count, 0)

        # Also test autopilot_hooks.collect_intake skips after_write when added == 0.
        hooks = delivery_mod.autopilot_hooks(SimpleNamespace(
            config=str(self.repo / ".loome" / "config" / "project.json"),
            db=str(self.tmp / "data.db"),
        ))
        with mock.patch.dict(os.environ, {
            **self.env,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        }, clear=True), mock.patch.object(work_item_sync, "pull_if_stale", return_value=(False, [])), \
                mock.patch.object(work_item_sync, "after_write") as hook_after_write_mock:
            hook_res = hooks["intake_collect"]()
        self.assertEqual((hook_res["added"], hook_res["deduped"]), (0, 1))
        self.assertEqual(hook_after_write_mock.call_count, 0)

        after = self.run_delivery("work-item", "show", item_id)["data"]
        self.assertEqual(after["rev"], before_rev)
        self.assertEqual(after.get("seen", []), [])
        self.assertEqual(after["prep_state"], "fresh")
        self.assertEqual(after["updated_at"], before["updated_at"])

    def test_emit_collected_intake_events_isolates_callback_errors_and_tick_no_dup_skip_warn(self) -> None:
        """[IT-743523ec] callback errors do not abort subsequent items; autopilot tick avoids duplicate skip warnings."""
        import delivery as delivery_mod

        with mock.patch.dict(os.environ, self.env, clear=True):
            db = data_mod.Data(str(self.tmp / "data.db"))
            rules = work_items_mod.load_rules(self.repo / "project" / "delivery" / "intake-rules.json")
            q = work_items_mod.WorkItems(db, "demo", rules)
            a1 = q.add(SimpleNamespace(
                source="gitlab", ref="group/proj#401", title="First", summary="",
                requester="pm", assignee="alice", type="feature", kind=None, repo=[], priority="P2",
                link=[], received_at=None, due=None, trigger=None, derived_from=[],
                depends_on=[], subject_version=None, bucket=None, channel_origin=None,
                callback=[], input_id=None, by="collector:gitlab",
            ))
            a2 = q.add(SimpleNamespace(
                source="gitlab", ref="group/proj#402", title="Second", summary="",
                requester="pm", assignee="alice", type="feature", kind=None, repo=[], priority="P2",
                link=[], received_at=None, due=None, trigger=None, derived_from=[],
                depends_on=[], subject_version=None, bucket=None, channel_origin=None,
                callback=[], input_id=None, by="collector:gitlab",
            ))
            calls: list[str] = []

            def flaky_emit(conf, db_arg, sr, ev_name, **kw):
                iid = kw["work_item"]["_id"]
                calls.append(iid)
                if iid == a1["id"]:
                    raise RuntimeError("cb boom")
                return {"fired": []}

            warn_list: list[str] = []
            with mock.patch.object(callbacks_mod, "emit_event", side_effect=flaky_emit):
                delivery_mod._emit_collected_intake_events(
                    SimpleNamespace(delivery={}), db, self.state_root, q, [a1, a2], warnings=warn_list,
                )
            self.assertEqual(calls, [a1["id"], a2["id"]])
            self.assertEqual(len(warn_list), 1)
            self.assertIn("cb boom", warn_list[0])

        # Non-dict proj_state["sources"] and already-warned source skip should not crash or duplicate warnings.
        cfg_file = self.state_root / "config" / "autopilot.json"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(json.dumps({"enabled": True, "intake_collect_interval_seconds": 0}), encoding="utf-8")
        ap_state = self.state_root / "autopilot" / "intake-collect.json"
        ap_state.parent.mkdir(parents=True, exist_ok=True)
        ap_state.write_text(json.dumps({"projects": {"demo": {"sources": ["corrupt"]}}}), encoding="utf-8")

        def warn_collect():
            return {
                "collected": 0, "added": 0, "deduped": 0,
                "sources": [{"source": "gitlab", "collected": 0, "added": 0, "deduped": 0,
                             "skipped": "glab_unavailable", "warning": "glab missing"}],
                "warnings": ["gitlab: glab missing"],
            }

        warn_collect.project_key = "demo"
        with mock.patch.dict(os.environ, self.env, clear=True):
            out = autopilot.tick(
                self.state_root,
                now=dt.datetime(2026, 12, 22, 9, 0, tzinfo=dt.timezone.utc),
                reader=FakeAdmissionReader(),
                intake_collect=warn_collect,
            )
        self.assertEqual(out["errors"], [])
        gitlab_warns = [w for w in out["warnings"] if "gitlab" in w]
        self.assertEqual(gitlab_warns, ["gitlab: glab missing"])

    def test_collect_py_bidirectional_reconcile_reasons_and_fail_closed(self) -> None:
        """[WI-923767c3] collect.py reconciles closed, reassigned, and terminal-labeled issues; fails closed on errors."""
        collect_mod = load_gitlab_collect()
        open_list = [
            {
                "title": "Still active issue",
                "labels": ["bug"],
                "assignees": [{"username": "alice"}],
                "state": "opened",
                "references": {"full": "group/proj#201"},
                "web_url": "https://gitlab.example.com/group/proj/-/issues/201",
            },
            {
                "title": "Already labeled for QA retest",
                "labels": ["bug", "已提测待回测"],
                "assignees": [{"username": "alice"}],
                "state": "opened",
                "references": {"full": "group/proj#202"},
                "web_url": "https://gitlab.example.com/group/proj/-/issues/202",
            },
            {
                "title": "Brand new already-released issue",
                "labels": ["feature", "已上线"],
                "assignees": [{"username": "alice"}],
                "state": "opened",
                "references": {"full": "group/proj#206"},
                "web_url": "https://gitlab.example.com/group/proj/-/issues/206",
            },
        ]
        by_endpoint = {
            "projects/group%2Fproj/issues/203": (0, json.dumps({
                "state": "closed",
                "labels": ["bug"],
                "assignees": [{"username": "alice"}],
            }), ""),
            "projects/group%2Fproj/issues/204": (0, json.dumps({
                "state": "opened",
                "labels": ["bug"],
                "assignees": [{"username": "qa_bot"}],
            }), ""),
            "projects/group%2Fproj/issues/205": (1, "", "500 Internal Server Error"),
            "projects/group%2Fproj/issues/207": (0, json.dumps({"message": "404 Not Found"}), ""),
        }

        def fake_runner(cmd, **kwargs):
            endpoint = cmd[2]
            if endpoint.startswith("issues?"):
                return subprocess.CompletedProcess(cmd, 0, json.dumps(open_list), "")
            rc, out, err = by_endpoint[endpoint]
            return subprocess.CompletedProcess(cmd, rc, out, err)

        local_open = [
            {"id": "wi-201", "ref": "group/proj#201", "status": "intake"},
            {"id": "wi-202", "ref": "group/proj#202", "status": "ready"},
            {"id": "wi-203", "ref": "group/proj#203", "status": "ready"},
            {"id": "wi-204", "ref": "group/proj#204", "status": "intake"},
            {"id": "wi-205", "ref": "group/proj#205", "status": "intake"},
            {"id": "wi-207", "ref": "group/proj#207", "status": "intake"},
            {"id": "wi-208", "ref": "group/proj#208", "status": "in_progress"},
        ]
        res = collect_mod.collect("alice", open_items=local_open, runner=fake_runner)

        # Only active issue #201 stays in collected items (#202 and #206 carry terminal labels).
        self.assertEqual([i["ref"] for i in res["items"]], ["group/proj#201"])
        # Reconcile emits archive instructions for #202 (label), #203 (closed), #204 (reassigned).
        # #201 stays open; #205 (exit 1) and #207 (malformed dict without state) fail closed;
        # #208 (in_progress) is excluded from silent archive reconciliation.
        rec_by_ref = {r["ref"]: r for r in res["reconcile"]}
        self.assertEqual(set(rec_by_ref), {"group/proj#202", "group/proj#203", "group/proj#204"})
        self.assertEqual(rec_by_ref["group/proj#202"]["reason_code"], "remote_label")
        self.assertEqual(rec_by_ref["group/proj#203"]["reason_code"], "remote_closed")
        self.assertEqual(rec_by_ref["group/proj#204"]["reason_code"], "remote_reassigned")
        self.assertIn("205", res.get("warning", ""))
        self.assertIn("207", res.get("warning", ""))

    def test_delivery_collect_reconcile_archives_and_closes_hitl(self) -> None:
        """[WI-923767c3] delivery.py work-item collect reconciles dry-run/apply and closes linked open HITL cards."""
        from core.handoff import hitl as hitl_mod

        added = self.run_delivery(
            "work-item", "add",
            "--source", "gitlab",
            "--ref", "group/proj#262",
            "--title", "Already handed to QA manually",
            "--type", "bug",
            "--priority", "P1",
        )["data"]
        item_id = added["id"]

        # Open a linked HITL decision card using the real intake_push origin['ref'] schema.
        card = hitl_mod.open_item(
            self.state_root,
            hitl_type="triage_decision",
            title="Confirm #262 priority?",
            choices=["accept", "defer"],
            admission_class="human_reply",
            work_item_id=item_id,
            questions=[{"question": "Confirm #262 priority?"}],
            origin={"kind": "record", "record_kind": "work_item", "ref": item_id},
        )
        self.assertEqual(card["status"], "open")

        bin_dir = self.tmp / "fake-bin-reconcile"
        bin_dir.mkdir(exist_ok=True)
        glab_path = bin_dir / "glab"
        glab_path.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "endpoint = sys.argv[2] if len(sys.argv) > 2 else ''\n"
            "if endpoint.startswith('issues?'):\n"
            "    sys.stdout.write('[]')\n"
            "elif endpoint == 'projects/group%2Fproj/issues/262':\n"
            "    sys.stdout.write(json.dumps({'state': 'opened', 'labels': ['已提测待回测'], 'assignees': [{'username': 'qa_user'}]}))\n"
            "else:\n"
            "    sys.exit(1)\n",
            encoding="utf-8",
        )
        os.chmod(glab_path, os.stat(glab_path).st_mode | stat.S_IXUSR)
        env_with_glab = {"PATH": f"{bin_dir}:{self.env.get('PATH', os.environ.get('PATH', ''))}"}

        # 1. Dry-run reports reconciled without archiving item or closing HITL card.
        dry = self.run_delivery(
            "work-item", "collect", "--source", "gitlab", "--dry-run", "--no-sync",
            env_override=env_with_glab,
        )["data"]
        self.assertEqual(dry["reconciled"], 1)
        self.assertEqual(dry["reconciled_items"][0]["reason_code"], "remote_label")
        self.assertEqual(self.run_delivery("work-item", "show", item_id)["data"]["status"], "intake")
        self.assertEqual(hitl_mod.get(self.state_root, card["id"])["status"], "open")

        # 2. Real run archives the work item and closes the linked HITL card.
        real = self.run_delivery(
            "work-item", "collect", "--source", "gitlab", "--no-sync",
            env_override=env_with_glab,
        )["data"]
        self.assertEqual(real["reconciled"], 1)
        self.assertEqual(len(real.get("closed_hitl") or []), 1)
        shown = self.run_delivery("work-item", "show", item_id)["data"]
        self.assertEqual(shown["status"], "archived")
        self.assertEqual(shown["reason_code"], "remote_label")
        closed_card = hitl_mod.get(self.state_root, card["id"])
        self.assertEqual(closed_card["status"], "closed")
        self.assertEqual(closed_card["close_reason"], "reconciled:remote_label")

        # 3. Filterable by structured reason_code via CLI.
        listed = self.run_delivery("work-item", "list", "--status", "archived", "--reason-code", "remote_label")["data"]
        self.assertTrue(any(i["id"] == item_id for i in listed))

        # 4. If the issue reappears as active (reopened / QA bounced), collect() reopens it to intake.
        glab_path.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "endpoint = sys.argv[2] if len(sys.argv) > 2 else ''\n"
            "if endpoint.startswith('issues?'):\n"
            "    sys.stdout.write(json.dumps([{\n"
            "        'title': 'Reopened QA bounce',\n"
            "        'labels': ['bug'],\n"
            "        'assignees': [{'username': 'alice'}],\n"
            "        'state': 'opened',\n"
            "        'references': {'full': 'group/proj#262'},\n"
            "        'web_url': 'https://gitlab.example.com/group/proj/-/issues/262',\n"
            "    }]))\n"
            "else:\n"
            "    sys.exit(1)\n",
            encoding="utf-8",
        )
        os.chmod(glab_path, os.stat(glab_path).st_mode | stat.S_IXUSR)
        reopened = self.run_delivery(
            "work-item", "collect", "--source", "gitlab", "--no-sync",
            env_override=env_with_glab,
        )["data"]
        self.assertEqual(reopened["reopened"], 1)
        self.assertTrue(any(i.get("reopened") and i.get("id") == item_id for i in reopened.get("items", [])))
        shown_reopened = self.run_delivery("work-item", "show", item_id)["data"]
        self.assertEqual(shown_reopened["status"], "intake")
        self.assertIsNone(shown_reopened.get("reason_code"))
        self.assertTrue(bool(shown_reopened.get("updated_at")))

        # 5. A previously prepped item that is archived and reopened bumps prep_epoch
        #    and becomes visible again in --view prep (never stranded invisible).
        added_p = self.run_delivery(
            "work-item", "add",
            "--source", "gitlab",
            "--ref", "group/proj#263",
            "--title", "Prepped then bounced",
            "--type", "feature",
            "--priority", "P1",
            "--assignee", "alice",
        )["data"]
        pid = added_p["id"]
        prep_file = self.tmp / "prep.json"
        prep_file.write_text(json.dumps({"type": "feature", "summary": "initial prep", "confidence": "high"}), encoding="utf-8")
        self.run_delivery("work-item", "prep-record", pid, "--data", f"@{prep_file}", "--by", "agent")
        pre_epoch = int(self.run_delivery("work-item", "show", pid)["data"].get("prep_epoch") or 0)

        glab_path.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "endpoint = sys.argv[2] if len(sys.argv) > 2 else ''\n"
            "if endpoint.startswith('issues?'):\n"
            "    sys.stdout.write('[]')\n"
            "elif endpoint == 'projects/group%2Fproj/issues/263':\n"
            "    sys.stdout.write(json.dumps({'state': 'closed', 'labels': ['feature'], 'assignees': [{'username': 'alice'}]}))\n"
            "else:\n"
            "    sys.exit(1)\n",
            encoding="utf-8",
        )
        os.chmod(glab_path, os.stat(glab_path).st_mode | stat.S_IXUSR)
        arch_p = self.run_delivery(
            "work-item", "collect", "--source", "gitlab", "--no-sync",
            env_override=env_with_glab,
        )["data"]
        self.assertEqual(arch_p["reconciled"], 1)

        glab_path.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "endpoint = sys.argv[2] if len(sys.argv) > 2 else ''\n"
            "if endpoint.startswith('issues?'):\n"
            "    sys.stdout.write(json.dumps([{\n"
            "        'title': 'Prepped then bounced',\n"
            "        'labels': ['feature'],\n"
            "        'assignees': [{'username': 'alice'}],\n"
            "        'state': 'opened',\n"
            "        'references': {'full': 'group/proj#263'},\n"
            "        'web_url': 'https://gitlab.example.com/group/proj/-/issues/263',\n"
            "    }]))\n"
            "else:\n"
            "    sys.exit(1)\n",
            encoding="utf-8",
        )
        os.chmod(glab_path, os.stat(glab_path).st_mode | stat.S_IXUSR)
        reopen_p = self.run_delivery(
            "work-item", "collect", "--source", "gitlab", "--no-sync",
            env_override=env_with_glab,
        )["data"]
        self.assertEqual(reopen_p["reopened"], 1)
        shown_p = self.run_delivery("work-item", "show", pid)["data"]
        self.assertEqual(shown_p["status"], "intake")
        self.assertGreater(int(shown_p.get("prep_epoch") or 0), pre_epoch)
        prep_view = self.run_delivery("work-item", "list", "--view", "prep")["data"]
        self.assertTrue(any(i["id"] == pid for i in prep_view))


if __name__ == "__main__":
    unittest.main()
