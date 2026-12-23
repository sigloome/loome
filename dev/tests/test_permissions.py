"""Permission policy rendering: Claude settings.json rules and Codex rules files.

The parity test checks that loome's rendered allow rules cover every rule the
workspace harness ran with (fixtures/workspace-allow-20261128.json), at the
layer the fixture names. Fake HOME and CODEX_HOME throughout.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_install import LoomeTestCase  # noqa: E402
from test_restore import RestoreTestCase  # noqa: E402

FIXTURE = json.loads((Path(__file__).resolve().parent / "fixtures/workspace-allow-20261128.json")
                     .read_text())
RULE_RE = re.compile(r"^prefix_rule\(pattern=\[(.*)\], decision=\"(allow|prompt|forbidden)\"\)$")
# `rm -rf` is no longer an ask rule: the rm guard hook allows temp dirs and refuses the rest.
ASKS = [r for r in FIXTURE["ask"] if r != "Bash(rm -rf *)"]


def parse(rule: str):
    """('cmd', words) for a Bash(...) rule, ('tool', (server, tool)) for an MCP tool rule."""
    if rule.startswith("Bash(") and rule.endswith(")"):
        body = rule[5:-1]
        body = body[:-2] if body.endswith(":*") else body.rstrip("*").rstrip()
        return "cmd", tuple(body.split())
    if rule.startswith("Edit("):
        return "file", rule[5:-1]
    parts = rule.split("__")
    assert len(parts) == 3 and parts[0] == "mcp", rule
    return "tool", (parts[1], parts[2])


def covered(rule: str, rendered: list[str]) -> bool:
    kind, want = parse(rule)
    for have_kind, have in map(parse, rendered):
        if have_kind != kind:
            continue
        if kind == "tool" and have == want:
            return True
        if kind == "cmd" and want[: len(have)] == have:
            return True
    return False


def codex_rules(path: Path) -> dict:
    out = {"allow": [], "prompt": [], "forbidden": []}
    lines = path.read_text().splitlines()
    for line in lines[1:]:
        m = RULE_RE.match(line)
        assert m, line
        out[m.group(2)].append(tuple(json.loads(f"[{m.group(1)}]")))
    return out


class PermissionTestCase(RestoreTestCase):
    @property
    def codex_home(self) -> Path:
        return self.home / ".codex"  # CODEX_HOME is unset in the tests

    def restore_env(self, env: str):
        return self.ok(self.loome("restore", "--env", env))

    def claude_permissions(self, base: Path | None = None) -> dict:
        return json.loads(((base or self.home) / ".claude/settings.json").read_text())["permissions"]


class ParityTests(PermissionTestCase):
    def test_local_user_rules_cover_the_workspace_allow_list(self):
        self.restore_env("local")
        perms = self.claude_permissions()
        missing = [r for r in FIXTURE["allow"]["loome"] if not covered(r, perms["allow"])]
        self.assertEqual(missing, [])
        # The destructive commands still ask (or are refused outright).
        self.assertEqual([r for r in ASKS if not covered(r, perms["ask"])], [])
        for words in (["git", "push", "--force"], ["git", "push", "-f"]):
            self.assertIn("Bash(" + " ".join(words) + ":*)", perms["deny"])
        # Person-layer rules are not loome's to add.
        self.assertEqual([r for r in FIXTURE["allow"]["person"] if covered(r, perms["allow"])], [])

    def test_ext_and_sync_permission_rules_by_environment(self):
        self.restore_env("local")
        local_claude = self.claude_permissions()["allow"]
        local_codex = codex_rules(self.codex_home / "rules/loome.rules")["allow"]
        for cmd in (
            ["python3", "~/.loome/install/loome.py", "ext", "list"],
            ["python3", "~/.loome/install/loome.py", "ext", "check"],
            ["python3", "~/.loome/install/loome.py", "sync"],
            ["python3", "~/.loome/install/loome.py", "ext", "add"],
            ["python3", "~/.loome/install/loome.py", "ext", "update"],
            ["python3", "~/.loome/install/loome.py", "ext", "enable"],
            ["python3", "~/.loome/install/loome.py", "ext", "disable"],
            ["python3", "~/.loome/install/loome.py", "ext", "remove"],
        ):
            self.assertIn("Bash(" + " ".join(cmd) + ":*)", local_claude)
            self.assertIn(tuple(cmd), local_codex)

        for env in ("cloud", "colleague", "bot"):
            self.restore_env(env)
            claude_allow = self.claude_permissions()["allow"]
            codex_allow = codex_rules(self.codex_home / "rules/loome.rules")["allow"]
            for sub in (("ext", "list"), ("ext", "check")):
                cmd = ["python3", "~/.loome/install/loome.py", *sub]
                self.assertIn("Bash(" + " ".join(cmd) + ":*)", claude_allow, env)
                self.assertIn(tuple(cmd), codex_allow, env)
            for sub in (("sync",), ("ext", "add"), ("ext", "update"),
                        ("ext", "enable"), ("ext", "disable"), ("ext", "remove")):
                cmd = ["python3", "~/.loome/install/loome.py", *sub]
                rule = "Bash(" + " ".join(cmd) + ":*)"
                self.assertNotIn(rule, claude_allow, env)
                self.assertFalse(covered(rule, claude_allow), (env, rule))
                self.assertNotIn(tuple(cmd), codex_allow, env)

    def test_codex_rules_keep_ask_and_deny_and_allow_only_loome_itself(self):
        # A Codex "allow" would run the command outside the sandbox; inside it, Codex
        # does not ask anyway, so the workspace commands need no Codex rule.
        self.restore_env("local")
        rules = codex_rules(self.codex_home / "rules/loome.rules")
        # loome's own commands only: its launcher and its delivery/store CLI.
        self.assertIn(("python3", "~/.loome/install/loome.py", "doctor"), rules["allow"])
        self.assertIn(("python3", "-B", "~/.loome/core/delivery-workflow/delivery.py", "test", "trigger"),
                      rules["allow"])
        self.assertEqual([w for w in rules["allow"] if w[:2] != ("python3", "~/.loome/install/loome.py")
                          and w[:3] != ("python3", "-B", "~/.loome/core/delivery-workflow/delivery.py")], [])
        prompts = ["Bash(" + " ".join(w) + ":*)" for w in rules["prompt"]]
        self.assertEqual([r for r in ASKS if not covered(r, prompts)], [])
        self.assertIn(("git", "push", "--force"), rules["forbidden"])

    def test_project_layer_carries_project_connector_tools(self):
        tools = [list(parse(r)[1]) for r in FIXTURE["allow"]["project"]]
        (self.repo / ".loome/config").mkdir(parents=True)
        (self.repo / ".loome/config/permissions.json").write_text(
            json.dumps({"tools": {"allow": tools}}))
        self.ok(self.install_repo())
        perms = self.claude_permissions(self.repo)
        self.assertEqual([r for r in FIXTURE["allow"]["project"] if not covered(r, perms["allow"])], [])
        self.assertNotIn("additionalDirectories", perms)  # .loome is inside the repo
        # Codex has no rules-file form for MCP tools; only commands are rendered.
        self.assertNotIn("mcp", (self.repo / ".codex/rules/loome.rules").read_text())


class UserRulesTests(PermissionTestCase):
    """The user's real rule shapes (the fixture's prefix rules: `Bash(x *)`, `Bash(git add*)`),
    a startup hook of another tool and sandbox keys: `migrate user` puts all of them into the env
    repo once each, restore on the same machine adds no second spelling, and a new machine gets
    them back."""

    def user_settings(self) -> dict:
        rules = [r.replace("<host>", "devbox") for r in FIXTURE["allow"]["loome"] + FIXTURE["allow"]["person"]
                 if r.startswith("Bash(") and r.endswith("*)")]
        tool = str(self.home / ".othertool/bin/entry.mjs")
        return {"permissions": {"allow": rules + ["mcp__gitlab__get_merge_request"],
                                "ask": list(FIXTURE["ask"]), "defaultMode": "bypassPermissions"},
                "hooks": {"SessionStart": [{"matcher": "startup", "hooks": [
                    {"type": "command", "command": f"node '{tool}' auto-update"}]}]},
                "sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True,
                            "filesystem": {"allowWrite": ["/private/tmp"]}}}

    def test_every_user_rule_reaches_the_env_repo_once_and_comes_back(self):
        settings = self.user_settings()
        self.write_json(self.home / ".claude/settings.json", settings)
        self.ok(self.install_user())
        person = self.tmp / "env-repo"
        person.mkdir()
        self.ok(self.loome("migrate", "user", "--to", str(person)))
        prof = json.loads((person / "environments/local.json").read_text())
        pol = prof["permissions"]["commands"]
        want = sorted({parse(r)[1] for r in settings["permissions"]["allow"] if r.startswith("Bash(")})
        self.assertEqual(sorted(tuple(w) for w in pol["allow"]), want)  # all of them, each once
        self.assertEqual(len(pol["ask"]), 3)
        self.assertEqual(prof["permissions"]["tools"]["allow"], [["gitlab", "get_merge_request"]])
        host = prof["hosts"]["claude-code"]
        self.assertEqual(host["settings"], {"sandbox": {"autoAllowBashIfSandboxed": True,
                                                        "filesystem": {"allowWrite": ["/private/tmp"]}}})
        self.assertEqual(host["hooks"][0]["event"], "SessionStart")
        self.assertIn("{home}/.othertool/bin/entry.mjs", json.dumps(host["hooks"]))
        self.assertNotIn(str(self.home), (person / "environments/local.json").read_text())

        # The same machine: nothing new in its settings, and no rule in two spellings.
        self.ok(self.restore("--env", "local", "--person", str(person)))
        perms = self.claude_permissions()
        for decision in ("allow", "ask"):
            keys = [spelling_key(r) for r in perms[decision] if r.startswith("Bash(")]
            # The fixture itself spells two rules twice (`git ls-tree *`, `git ls-tree*`): only
            # those repeat, and the env repo holds each once (above).
            theirs = [spelling_key(r) for r in settings["permissions"][decision] if r.startswith("Bash(")]
            self.assertEqual(len(keys) - len(set(keys)), len(theirs) - len(set(theirs)), decision)
        for r in settings["permissions"]["allow"]:
            self.assertIn(r, perms["allow"])  # the user's own spelling stays
        hooks = json.loads((self.home / ".claude/settings.json").read_text())["hooks"]["SessionStart"]
        self.assertEqual(sum(1 for g in hooks if g == settings["hooks"]["SessionStart"][0]), 1)
        doctor = self.loome("doctor", "--user")
        self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)

        # A new machine gets every rule, the hook (with its own home) and the sandbox keys.
        other = self.tmp / "machine2"
        other.mkdir()
        env2 = dict(self.env, HOME=str(other), CODEX_HOME=str(other / ".codex"))
        self.ok(self.loome("install", env=env2))
        proc = self.loome("restore", "--env", "local", "--person", str(person), env=env2)
        self.assertIn(proc.returncode, (0, 3), proc.stdout + proc.stderr)
        new = json.loads((other / ".claude/settings.json").read_text())
        self.assertEqual([r for r in settings["permissions"]["allow"] if not covered(r, new["permissions"]["allow"])], [])
        self.assertEqual([r for r in ASKS if not covered(r, new["permissions"]["ask"])], [])
        self.assertIn(str(other / ".othertool/bin/entry.mjs"), json.dumps(new["hooks"]["SessionStart"]))
        self.assertEqual(new["sandbox"], {"enabled": True, "autoAllowBashIfSandboxed": True,
                                          "filesystem": {"allowWrite": ["/private/tmp"]}})
        self.assertEqual(new["permissions"]["defaultMode"], "bypassPermissions")
        # Its hook and settings are loome's there: another environment takes them out again.
        self.ok(self.loome("restore", "--env", "bot", env=env2))
        new = json.loads((other / ".claude/settings.json").read_text())
        self.assertNotIn("othertool", json.dumps(new))
        self.assertNotIn("autoAllowBashIfSandboxed", json.dumps(new))

    def test_hosts_outside_local_are_refused(self):
        person = self.make_person(servers={})
        self.write_json(person / "environments/cloud.json",
                        {"hosts": {"claude-code": {"settings": {"sandbox": {"autoAllowBashIfSandboxed": True}}}}})
        proc = self.restore("--env", "cloud", "--person", str(person))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("hosts", proc.stderr)


def spelling_key(rule: str):
    """One key for the spellings of one Bash rule, as the adapter's rule_key() keeps them: an exact
    rule and a prefix rule of the same words are two rules (loome renders both `git -* push` and
    `git -* push *`)."""
    return parse(rule), rule.endswith("*)")


def claude_matches(rules: list[str], command: str) -> bool:
    """Whether a Bash rule matches the command, as Claude Code's wildcards do (docs, "Wildcard
    patterns"): `*` matches any characters (spaces too); a trailing `:*` (or ` *`) also matches the
    bare prefix only when it is the rule's only wildcard, so `Bash(* --help *)` misses `npm --help`.
    A trailing `:*` after another `*` is no wildcard: `Bash(git -* push:*)` let `git -C p push origin x`
    through in 2.1.347 and 2.1.351, where `Bash(git -* push *)` asked."""
    for rule in rules:
        if not (rule.startswith("Bash(") and rule.endswith(")")):
            continue
        body, tail = rule[5:-1], ""
        if body.endswith(":*") and "*" in body[:-2]:
            continue
        if body.endswith(":*") or body.endswith(" *"):
            body = body[:-2]
            tail = " .*" if "*" in body else "( .*)?"
        if re.fullmatch(".*".join(map(re.escape, body.split("*"))) + tail, command):
            return True
    return False


class LayerTests(PermissionTestCase):
    def test_git_ask_and_deny_rules_also_cover_global_options_before_the_subcommand(self):
        # Claude Code matches words as written, so `Bash(git push:*)` never sees `git -C <path> push`,
        # `git --git-dir=<dir> push` or `git --no-pager push`.
        self.restore_env("local")
        perms = self.claude_permissions()
        self.assertTrue([r for r in perms["ask"] if r.startswith("Edit(/") and r.endswith("/config/loome.json)")])
        denied = ["git --git-dir=x push --force", "git --git-dir x push -f",
                  "git --work-tree=w --git-dir=x push --force-with-lease", "git --no-pager push --force",
                  "git -C p push --force", "git -c k=v push -f", "git -C p --no-pager push --force",
                  "git --git-dir=x push --force origin main", "git -C p push -f origin HEAD:refs/heads/x"]
        asked = ["git --no-pager branch -D x", "git --work-tree=w branch -D x", "git --work-tree w branch -D x",
                 "git --git-dir=x reset --hard", "git -C p push", "git -c k=v reset --hard",
                 "git --no-pager -C p worktree remove w", "git -C p reset --hard", "git --no-pager push",
                 "git -C p checkout .", "git -C p push origin HEAD:refs/heads/x", "git -C p branch -D x"]
        for command in denied:
            self.assertTrue(claude_matches(perms["deny"], command), command)
        for command in asked:
            self.assertTrue(claude_matches(perms["ask"] + perms["deny"], command), command)
        for command in ("git --no-pager status", "git --git-dir=x log", "git -C p diff"):
            self.assertFalse(claude_matches(perms["ask"] + perms["deny"], command), command)
        # Stricter rules only: no allow rule starts with a global option, so allow is unchanged.
        self.assertFalse([r for r in perms["allow"] if r.startswith("Bash(git -")])

    def test_upgrade_replaces_the_git_rules_that_matched_nothing(self):
        # An install before this fix left `git -* push:*`; its owner may also hold that spelling as their own.
        settings = self.home / ".claude/settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"permissions": {"ask": ["Bash(git -* push:*)"],
                                                        "deny": ["Bash(git -* push --force:*)"]}}))
        self.restore_env("local")
        perms = self.claude_permissions()
        self.assertTrue(claude_matches(perms["ask"], "git -C p push origin HEAD:refs/heads/x"))
        self.assertTrue(claude_matches(perms["deny"], "git -C p push --force origin HEAD:refs/heads/x"))

    def test_broad_rules_come_only_from_the_owners_env_repo(self):
        # loome holds no broad rule (2026-11-30): they are the owner's, in the env repo's
        # environments/local.json, and only the local environment renders them.
        self.ok(self.install_user())
        self.restore_env("local")
        self.assertNotIn("Bash(python3:*)", self.claude_permissions()["allow"])
        person = self.make_person(servers={})
        self.write_json(person / "environments/local.json",
                        {"permissions": {"commands": {"allow": [["python3"]]}}})
        self.ok(self.restore("--env", "local", "--person", str(person)))
        self.assertIn("Bash(python3:*)", self.claude_permissions()["allow"])
        self.ok(self.restore("--env", "bot", "--person", str(person)))
        perms = self.claude_permissions()
        self.assertNotIn("Bash(python3:*)", perms["allow"])
        self.assertIn("Bash(git status:*)", perms["allow"])
        self.assertNotIn(("python3",), codex_rules(self.codex_home / "rules/loome.rules")["allow"])

    def test_user_install_can_read_its_own_root(self):
        self.ok(self.install_user())
        root = str((self.home / ".loome").resolve())
        perms = self.claude_permissions()
        self.assertEqual(perms["additionalDirectories"], [root])
        self.assertIn(f"Edit(/{root}/secrets.env)", perms["deny"])
        self.assertNotIn(f"Read(/{root}/secrets.env)", perms["deny"])
        self.assertNotIn("Read(~/.loome/secrets.env)", perms["deny"])

    def test_upgrade_removes_legacy_secrets_read_deny_even_without_record(self):
        settings = self.home / ".claude/settings.json"
        settings.parent.mkdir(parents=True)
        root = str((self.home / ".loome").resolve())
        settings.write_text(json.dumps({"permissions": {"deny": [
            f"Read(/{root}/secrets.env)", "Read(~/.loome/secrets.env)"]}}))
        self.ok(self.install_user())
        deny = self.claude_permissions()["deny"]
        self.assertIn(f"Edit(/{root}/secrets.env)", deny)
        self.assertNotIn(f"Read(/{root}/secrets.env)", deny)
        self.assertNotIn("Read(~/.loome/secrets.env)", deny)

    def test_user_rules_are_kept_even_when_identical_to_loome_rules(self):
        settings = self.home / ".claude/settings.json"
        settings.parent.mkdir(parents=True)
        mine = {"permissions": {"allow": ["Bash(git status:*)", "Bash(python3:*)", "Bash(git log*)"],
                                "ask": ["Bash(make deploy)"]}}
        settings.write_text(json.dumps(mine))
        self.restore_env("local")
        allow = self.claude_permissions()["allow"]
        self.assertEqual(allow.count("Bash(git status:*)"), 1)
        # Switching to bot drops loome's broad rules, never the user's identical one.
        self.restore_env("bot")
        self.assertIn("Bash(python3:*)", self.claude_permissions()["allow"])
        self.ok(self.loome("uninstall", "--user"))
        self.assertEqual(json.loads(settings.read_text()), mine)
        self.assertFalse((self.codex_home / "rules/loome.rules").exists())

    def test_rules_of_a_person_override_go_when_the_environment_changes(self):
        person = self.make_person(servers={})
        self.write_json(person / "environments/local.json",
                        {"permissions": {"commands": {"allow": [["terraform"]]}}})
        self.ok(self.restore("--env", "local", "--person", str(person)))
        self.assertIn("Bash(terraform:*)", self.claude_permissions()["allow"])
        self.ok(self.restore("--env", "bot", "--person", str(person)))
        self.assertNotIn("Bash(terraform:*)", self.claude_permissions()["allow"])

    def test_a_shrinking_policy_leaves_no_orphans(self):
        cfg = self.write_json(self.home / ".loome/config/permissions.json",
                              {"commands": {"allow": [["make", "test"]]}})
        self.ok(self.install_user())
        self.assertIn("Bash(make test:*)", self.claude_permissions()["allow"])
        self.write_json(cfg, {})
        self.ok(self.install_user())
        self.assertNotIn("Bash(make test:*)", self.claude_permissions()["allow"])

    def test_another_clone_cleans_up_committed_repo_rules(self):
        cfg = self.write_json(self.repo / ".loome/config/permissions.json",
                              {"commands": {"allow": [["make", "test"]]}})
        self.ok(self.install_repo())
        self.assertIn("Bash(make test:*)", self.claude_permissions(self.repo)["allow"])
        self.git("add", "-A")
        # Disable background git maintenance so auto-repack does not race the local clone below.
        self.git("-c", "maintenance.auto=0", "commit", "-qm", "install loome")
        other = self.tmp / "other"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(other)], check=True, env=self.env)
        self.write_json(other / cfg.relative_to(self.repo), {})
        self.ok(self.loome("install", "--repo", str(other)))
        self.assertNotIn("Bash(make test:*)", self.claude_permissions(other)["allow"])
        self.ok(self.loome("uninstall", "--repo", str(other)))
        self.assertFalse((other / ".claude/settings.json").exists())

    def test_a_lost_record_does_not_make_rules_permanent(self):
        self.ok(self.install_user())
        (self.home / ".loome/permission-rules.json").unlink()
        self.ok(self.install_user())
        self.assertEqual(self.claude_permissions()["allow"].count("Bash(git status:*)"), 1)
        self.ok(self.loome("uninstall", "--user"))
        self.assertFalse((self.home / ".claude/settings.json").exists())

    def test_upgrade_from_an_install_without_a_record_keeps_user_rules(self):
        # An install made before the record existed: no ledger flag, no record file.
        settings = self.home / ".claude/settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"permissions": {"allow": ["Bash(git status:*)"]}}))
        self.ok(self.install_user())
        root = self.home / ".loome"
        led = json.loads((root / "install-ledger.json").read_text())
        led.pop("permission_record")
        (root / "install-ledger.json").write_text(json.dumps(led))
        (root / "permission-rules.json").unlink()
        # What such an install wrote: the user's rule plus the older doctor rule only.
        doc = json.loads(settings.read_text())
        doc["permissions"] = {"allow": ["Bash(git status:*)",
                                        "Bash(python3 ~/.loome/install/loome.py doctor:*)"]}
        settings.write_text(json.dumps(doc))
        self.ok(self.install_user())
        self.ok(self.loome("uninstall", "--user"))
        self.assertEqual(json.loads(settings.read_text()),
                         {"permissions": {"allow": ["Bash(git status:*)"]}})

    def test_broken_policy_does_not_block_uninstall(self):
        self.ok(self.install_user())
        self.write_json(self.home / ".loome/config/permissions.json",
                        {"commands": {"allow": [["make *"]]}})
        self.ok(self.loome("uninstall", "--user"))
        self.assertFalse((self.home / ".claude/settings.json").exists())

    def test_claude_config_dir_moves_the_rules(self):
        alt = self.tmp / "claude-config"
        env = dict(self.env, CLAUDE_CONFIG_DIR=str(alt))
        self.ok(self.loome("install", env=env))
        self.assertIn("Bash(git status:*)",
                      json.loads((alt / "settings.json").read_text())["permissions"]["allow"])
        self.assertFalse((self.home / ".claude/settings.json").exists())
        self.ok(self.loome("uninstall", "--user", env=env))
        self.assertFalse((alt / "settings.json").exists())

    def test_upgrade_takes_over_the_doctor_rule_an_older_loome_wrote(self):
        settings = self.home / ".claude/settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"permissions": {"allow": [
            "Bash(python3 ~/.loome/install/loome.py doctor:*)"]}}))
        self.ok(self.install_user())
        allow = self.claude_permissions()["allow"]
        self.assertEqual(allow.count("Bash(python3 ~/.loome/install/loome.py doctor:*)"), 1)
        self.ok(self.loome("uninstall", "--user"))
        self.assertFalse(settings.exists())

    def test_config_layer_adds_rules_and_bad_policy_is_refused(self):
        cfg = self.home / ".loome/config"
        cfg.mkdir(parents=True)
        (cfg / "permissions.json").write_text(json.dumps(
            {"commands": {"allow": [["make", "test"]], "deny": [["make", "deploy"]]}}))
        self.ok(self.install_user())
        perms = self.claude_permissions()
        self.assertIn("Bash(make test:*)", perms["allow"])
        self.assertIn("Bash(make deploy:*)", perms["deny"])
        (cfg / "permissions.json").write_text(json.dumps({"commands": {"allow": [["make *"]]}}))
        proc = self.install_user()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("permissions.json", proc.stdout + proc.stderr)


@unittest.skipUnless(shutil.which("codex"), "codex CLI not installed")
class CodexExecpolicyTests(PermissionTestCase):
    def check(self, *cmd) -> str | None:
        p = subprocess.run(["codex", "execpolicy", "check", "--rules",
                            str(self.codex_home / "rules/loome.rules"), *cmd],
                           capture_output=True, text=True, env=self.env, check=True)
        return json.loads(p.stdout).get("decision")  # None: no rule matched

    def test_real_codex_reads_the_rules(self):
        self.restore_env("local")
        self.assertEqual(self.check("python3", "~/.loome/install/loome.py", "doctor"), "allow")
        self.assertIsNone(self.check("python3", "x.py"))  # sandboxed, no escalation rule
        self.assertEqual(self.check("git", "checkout", "--", "."), "prompt")
        self.assertEqual(self.check("git", "push", "origin", "main"), "prompt")
        self.assertIsNone(self.check("rm", "-rf", "build"))  # the rm guard hook decides, not an ask rule
        self.assertEqual(self.check("git", "push", "--force", "origin", "main"), "forbidden")


if __name__ == "__main__":
    unittest.main()
