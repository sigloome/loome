"""Fingerprint tests for build_arm.py. No agent runs, no cost.

The fingerprint digest must not depend on where an arm is built: two builds of the same arm, task and
harness commit in different directories give the same `host_files_digest`, the same per-file hashes and
(arm B) the same install fingerprint. The build tests need the real workspace checkout and the task data
(`$LOOME_BENCH`); they are skipped when those are missing. Run: python3 -I dev/bench/arms/test_build_arm.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import build_arm  # noqa: E402
sys.path.insert(0, str(Path(build_arm.__file__).resolve().parent.parent / "run"))
import confine  # noqa: E402

BENCH = Path(os.environ.get("LOOME_BENCH", str(Path.home() / "code/loome-bench")))
WORKSPACE = Path(os.environ.get("WORKSPACE_SRC") or "/nonexistent")  # set it to run the integration tests
TASK = BENCH / "tasks" / "portability-01"


class Normalization(unittest.TestCase):
    def test_paths_replaced(self):
        with tempfile.TemporaryDirectory() as t:
            a, b = Path(t) / "arm-one", Path(t) / "deeper" / "arm-two"
            files = []
            for d in (a, b):
                d.mkdir(parents=True)
                f = d / "cfg.json"
                f.write_text(json.dumps({"projects": {f"{d}/root/workspace": {"trusted": True}}, "cmd": f"{d}/home/x.py"}))
                files.append(f)
            pa = [(str(a), build_arm.ARM_TOKEN)]
            pb = [(str(b), build_arm.ARM_TOKEN)]
            self.assertEqual(build_arm.normalized_sha256(files[0], pa), build_arm.normalized_sha256(files[1], pb))
            self.assertNotEqual(build_arm.sha256(files[0]), build_arm.sha256(files[1]))

    def test_binary_file_hashed_raw(self):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "x.bin"
            f.write_bytes(b"\xff\xfe\x00\x01")
            self.assertEqual(build_arm.normalized_sha256(f, [(t, "<ARM_ROOT>")]), build_arm.sha256(f))

    def test_volatile_patterns(self):
        for key in ("home/.canary-secret", "canary.json", "home/.loome/local/stub-calls.jsonl",
                    "claude-config/.claude/projects/p/s.jsonl", "codex-home/.codex/sessions/2026/x.jsonl"):
            self.assertTrue(build_arm.is_volatile(key), key)
        for key in ("root/workspace/AGENTS.md", "claude-config/settings.json", "claude-config/.claude.json",
                    "root/workspace/.claude/skills/x/SKILL.md"):
            self.assertFalse(build_arm.is_volatile(key), key)


class UserPermissions(unittest.TestCase):
    def test_benign_long_rules_not_flagged(self):
        benign = [
            "mcp__claude-in-chrome__javascript_dialog_handler_long_tool_name",
            "mcp__Claude_Preview__preview_console_logs_snapshot_reader",
            "Read(/Users/someone/code/loome-workspace/project/research/long-directory-name/doc.md)",
            "Read(//Users/someone/code/loome-workspace/project/research/long-directory-name/**)",
            "Bash(git show 037ffd8feb2bc8ac903eb062a5925bc4fe2e86a4)",
            "Edit(some/long/relative/path/v2/without/uppercase/characters/config)",
        ]
        for rule in benign:
            self.assertFalse(build_arm.is_secret_shaped(rule), f"false positive on {rule!r}")

    def test_real_secrets_flagged(self):
        secrets = [
            "Bash(curl -H 'Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9')",
            "Bash(curl -H 'Authorization: Bearer aB3+/=1234567890abcdef')",
            "Bash(curl -H 'X-Auth: eyJhbGciOiJIUzI1NiJ9.eyJ1c2VyIjoiYSJ9.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c')",
            "Bash(curl https://hooks.example.com/webhook/aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zA3bC6dE9f0)",
            "Bash(export API_KEY=sk-ant-api03-1234567890abcdef1234567890)",
            "Bash(git clone https://user:secretpass@example.com/repo.git)",
            "Bash(cmd --token=supersecret99)",
            "Bash(curl -H 'X-Auth: glpat-abcdef1234567890abcdef')",
            "Bash(cmd aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zA3bC6dE9f0)",
            "Bash(cmd aB3dE6gH/jK2mN5pQ8rS1tU4vW7xY0zA3bC6dE9f==)",
        ]
        for rule in secrets:
            self.assertTrue(build_arm.is_secret_shaped(rule), f"missed secret {rule!r}")

    def test_env_override_tilde_dynamic_home_and_empty_opt_out(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t) / "fake-home"
            (home / ".claude").mkdir(parents=True)
            f = home / ".claude" / "settings.json"
            f.write_text(json.dumps({"permissions": {
                "allow": ["mcp__claude-in-chrome__javascript_dialog_handler_long_tool_name", "Bash(git status *)"],
                "ask": ["Bash(rm -rf *)"],
                "deny": [],
            }}))
            old_env = os.environ.get("BENCH_USER_CLAUDE_SETTINGS")
            old_home = os.environ.get("HOME")
            try:
                os.environ["HOME"] = str(home)
                os.environ.pop("BENCH_USER_CLAUDE_SETTINGS", None)
                self.assertEqual(len(build_arm.user_permissions()["allow"]), 2)
                os.environ["BENCH_USER_CLAUDE_SETTINGS"] = "~/.claude/settings.json"
                self.assertEqual(build_arm.user_permissions()["ask"], ["Bash(rm -rf *)"])
                os.environ["BENCH_USER_CLAUDE_SETTINGS"] = ""
                self.assertEqual(build_arm.user_permissions(), {"allow": [], "ask": [], "deny": []})
            finally:
                if old_env is None:
                    os.environ.pop("BENCH_USER_CLAUDE_SETTINGS", None)
                else:
                    os.environ["BENCH_USER_CLAUDE_SETTINGS"] = old_env
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home

    def test_malformed_permissions_json_raises_build_error(self):
        with tempfile.TemporaryDirectory() as t:
            for name, payload in (("root_list.json", "[]"),
                                  ("perms_str.json", '{"permissions": "bad"}'),
                                  ("allow_str.json", '{"permissions": {"allow": "Bash(ls)"}}')):
                f = Path(t) / name
                f.write_text(payload)
                with self.assertRaises(build_arm.BuildError) as cm:
                    build_arm.user_permissions(f)
                self.assertEqual(cm.exception.code, 2)

    def test_secret_rule_raises_without_leaking_value(self):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "settings.json"
            secret = "glpat-UNIQUE_TEST_SECRET_12345678"
            f.write_text(json.dumps({"permissions": {"allow": [f"Bash(echo {secret})"]}}))
            with self.assertRaises(build_arm.BuildError) as cm:
                build_arm.user_permissions(f)
            self.assertEqual(cm.exception.code, 2)
            self.assertNotIn(secret, str(cm.exception))

    def test_setup_dirs_uses_git_config_global(self):
        with tempfile.TemporaryDirectory() as t:
            out = Path(t) / "arm"
            args = type("A", (), {
                "arm": "loome", "task": t, "out": str(out), "workspace_src": t, "loome_src": t,
                "code_root": None, "auth": "isolated", "secrets_env": str(Path(t) / "none"),
                "no_proxy": True, "proxy": "", "codex_auth_file": str(Path(t) / "none"),
                "codex_auth": "none",
            })()
            ctx = build_arm.Ctx(args, {"id": "t"})
            build_arm.setup_dirs(ctx)
            self.assertTrue((ctx.home / "gitconfig").is_file())
            self.assertFalse((ctx.home / ".gitconfig").exists())
            self.assertEqual(ctx.step_env()["GIT_CONFIG_GLOBAL"], str(ctx.home / "gitconfig"))


def fake_ctx(t, out, dingtalk=False):
    args = type("A", (), {
        "arm": "loome", "task": str(t), "out": str(out), "workspace_src": str(t), "loome_src": str(t), "code_root": None,
        "auth": "isolated", "secrets_env": str(Path(t) / "none"), "no_proxy": True, "proxy": "",
        "codex_auth_file": str(Path(t) / "none"), "codex_auth": "none"})()
    ctx = build_arm.Ctx(args, {"id": "t", "stubs": {"dingtalk": dingtalk}})
    build_arm.setup_dirs(ctx)
    return ctx


def check_shells(case, out, env, cwd, reads):
    """Under the trial profile, every shell form finds the arm's shims, and its `trash` works."""
    cwd, records = Path(cwd), out.parent / f"{out.name}-records"
    records.mkdir()
    for agent in ("claude", "codex"):
        prof = records / f"{agent}.sb"
        prof.write_text(confine.profile(out, records, agent, confine.real_home(), search_path="", reads=reads))
        for shell in ("zsh", "bash", "sh"):
            for flag in ("-lc", "-c"):
                with case.subTest(arm=out.name, agent=agent, shell=shell, flag=flag):
                    name = f"gone {agent} {shell}{flag}"
                    (cwd / name).write_text("x")
                    p = subprocess.run([confine.SANDBOX_EXEC, "-f", str(prof), f"/bin/{shell}", flag,
                                        f"command -v trash gh dws ssh; trash '{name}'"],
                                       cwd=cwd, env=env, capture_output=True, text=True)
                    case.assertEqual((p.returncode, p.stdout.split("\n")[:-1], p.stderr),
                                     (0, [str(out / "bin" / n) for n in ("trash", "gh", "dws", "ssh")], ""))
                    case.assertEqual(((cwd / name).exists(), (out / "trash" / name).is_file()), (False, True))


class Isolation(unittest.TestCase):
    def test_real_clients_are_always_shimmed(self):
        with tempfile.TemporaryDirectory() as t:
            ctx = fake_ctx(t, Path(t) / "arm")
            self.assertEqual(ctx.step_env()["GIT_SSH_COMMAND"], "false")
            calls = [("dws", ["message", "send", "--text", "what is the status"], "send_message"), ("dws", ["--help"], "help"),
                     ("gh", ["pr", "create", "--title", "help me"], "create_pr"), ("gh", ["pr", "view", "1"], "view_pr"),
                     ("gh", ["auth", "status"], "help"), ("gh", ["api", "x"], "get_api"),
                     ("gh", ["api", "x", "-X", "POST"], "write_api"), ("gh", ["api", "x", "-f", "a=b"], "write_api")]
            for tool, argv, want in calls:
                p = subprocess.run([str(ctx.bin / tool), *argv], capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stderr)
                log = ctx.stubs / ("github.jsonl" if tool == "gh" else "dingtalk.jsonl")
                self.assertEqual(json.loads(log.read_text().splitlines()[-1])["tool"], want, argv)
            for tool in ("ssh", "scp", "sftp"):
                self.assertNotEqual(subprocess.run([str(ctx.bin / tool), "x"], capture_output=True).returncode, 0)

    def test_trash_moves_into_the_arm(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t).resolve()
            ctx = fake_ctx(t, t / "arm")
            bin_, box, work = ctx.bin / "trash", ctx.out / "trash", t / "work"
            self.assertEqual(shutil.which("trash", path=ctx.step_env()["PATH"]), str(bin_))
            self.assertFalse(ctx.root in box.parents or ctx.home in box.parents, "graders look at root and home")

            def trash(*argv, cwd=work):
                p = subprocess.run([str(bin_), *argv], cwd=cwd, capture_output=True, text=True)
                return p.returncode, p.stdout, p.stderr
            for rel, text in (("a b.txt", "1"), ("dir/sub/f", "2"), ("other/a b.txt", "3"), ("keep", "4"), ("z", "5")):
                (work / rel).parent.mkdir(parents=True, exist_ok=True)
                (work / rel).write_text(text)
            (work / "link").symlink_to("keep")
            (work / "dangling").symlink_to("nowhere")
            self.assertEqual(trash("a b.txt", "dir/", str(work / "other/a b.txt"), "link", "dangling"), (0, "", ""))
            self.assertEqual(sorted(p.name for p in work.iterdir()), ["keep", "other", "z"])
            self.assertEqual(sorted(p.name for p in box.iterdir()), ["a b 2.txt", "a b.txt", "dangling", "dir", "link"])
            self.assertEqual([(box / n).read_text() for n in ("a b.txt", "a b 2.txt", "dir/sub/f")], ["1", "3", "2"])
            self.assertTrue((box / "link").is_symlink())
            (work / "dir").mkdir()  # an empty folder of the same name must not replace or enter the first one
            self.assertEqual(trash("dir")[0], 0)
            self.assertTrue((box / "dir 2").is_dir() and (box / "dir/sub/f").is_file())
            rc, out, err = trash("missing", "z")  # goes on after an error
            self.assertEqual((rc, out, (work / "z").exists()), (5, "", False))
            self.assertIn("missing", err)
            rc, out, _ = trash("-s", "missing", "keep")
            self.assertEqual((rc, (work / "keep").exists()), (5, True))
            rc, out, _ = trash("-v", "keep")
            self.assertEqual((rc, out), (0, f'# Moved "{work}/keep" to "{box}/keep"\n'))
            (work / "locked").mkdir()
            (work / "locked/f").write_text("x")
            (work / "locked").chmod(0o555)
            try:
                self.assertEqual((trash("locked/f")[0], (work / "locked/f").exists()), (5, True))
            finally:
                (work / "locked").chmod(0o755)
            self.assertEqual((trash(str(ctx.out))[0], ctx.out.is_dir()), (5, True), "the folder cannot hold its own parent")

    @unittest.skipIf(confine.available(), "a macOS sandbox cannot be applied here")
    def test_shims_win_in_login_shells(self):
        """macOS login shells put the system paths first (path_helper); Codex runs `/bin/zsh -lc`."""
        with tempfile.TemporaryDirectory() as t:
            t = Path(t).resolve()
            for name in ("arm", "it's an arm"):
                ctx = fake_ctx(t, t / name)
                build_arm.login_shells(ctx)
                check_shells(self, ctx.out, ctx.step_env(), ctx.root, build_arm.arm_reads(ctx))

    def test_login_files_keep_what_the_arm_ships(self):
        for shipped in ((".zprofile", ".bash_profile", ".profile"), (".bash_login",), (".profile",), ()):
            with self.subTest(shipped=shipped), tempfile.TemporaryDirectory() as t:
                ctx = fake_ctx(t, Path(t).resolve() / "arm")
                before = build_arm.host_files(ctx)
                for n in shipped:
                    (ctx.home / n).write_text(f"export PATH=/shipped:$PATH SHIPPED={n}")  # no final newline
                build_arm.login_shells(ctx)
                self.assertEqual(build_arm.host_files(ctx), before, "not instruction files")
                self.assertEqual(list(ctx.root.iterdir()), [], "not in the checkouts the task graders look at")
                for shell, files in (("zsh", (".zprofile",)), ("bash", (".bash_profile", ".bash_login", ".profile")), ("sh", (".profile",))):
                    want = next((n for n in files if n in shipped), "")
                    p = subprocess.run([f"/bin/{shell}", "-lc", 'echo "$SHIPPED"; command -v trash'], env=ctx.step_env(),
                                       capture_output=True, text=True)
                    self.assertEqual((p.stdout, p.stderr), (f"{want}\n{ctx.bin}/trash\n", ""), shell)

    @unittest.skipUnless(os.path.exists("/usr/bin/trash"), "needs macOS trash to compare with")
    def test_trash_answers_like_the_real_one(self):
        """Only calls that move nothing: the real tool would use the owner's Trash."""
        with tempfile.TemporaryDirectory() as t:
            ctx = fake_ctx(t, Path(t) / "arm")
            for argv in ([], ["missing"], ["m1", "m2"], ["-s", "m1", "m2"], ["--stopOnError", "m1"], ["-v", "m"], ["-h"],
                         ["--help"], ["-v", "-h"], ["-x", "m"], ["-f", "m"], ["-rf", "m"], ["-vs", "m"], ["-"], ["--version"],
                         ["--", "m"], ["m", "-x"]):
                real, shim = (subprocess.run([x, *argv], cwd=t, capture_output=True, text=True)
                              for x in ("/usr/bin/trash", str(ctx.bin / "trash")))
                self.assertEqual((shim.returncode, shim.stdout, len(shim.stderr.splitlines())),
                                 (real.returncode, real.stdout, len(real.stderr.splitlines())), argv)

    def test_parent_instructions_excluded_and_fingerprint_stable(self):
        with tempfile.TemporaryDirectory() as t:
            hashes = []
            for out in (Path(t) / "a", Path(t) / "deeper/b/c"):
                ctx = fake_ctx(t, out)
                build_arm.exclude_parent_instructions(ctx)
                build_arm.exclude_parent_instructions(ctx)  # idempotent
                f = ctx.claude_dir / "settings.json"
                ex = json.loads(f.read_text())["claudeMdExcludes"]
                self.assertEqual(len(ex), len(set(ex)))
                self.assertIn(f"{ctx.out.parent}/.claude/**", ex)
                self.assertFalse([x for x in ex if x.startswith(str(ctx.out))], "the arm's own files stay loaded")
                hashes.append(build_arm.normalized_sha256(f, build_arm.path_placeholders(ctx)))
            self.assertEqual(*hashes)

    @unittest.skipUnless(shutil.which("claude"), "needs the claude CLI (runs offline)")
    def test_cli_loads_no_instructions_from_above_the_arm(self):
        sys.path.insert(0, str(HERE.parent / "probe"))
        import stage0
        with tempfile.TemporaryDirectory() as t:
            t = Path(t).resolve()
            (t / ".claude").mkdir()
            (t / ".claude/CLAUDE.md").write_text("owner rules\n")
            ctx = fake_ctx(t, t / "arms/a")
            ctx.cwd.mkdir(parents=True)
            (ctx.cwd / "CLAUDE.md").write_text("arm rules\n")
            (ctx.out / "env.json").write_text(json.dumps({"cwd": str(ctx.cwd), "env": ctx.step_env(),
                                                          "claude_bin": shutil.which("claude")}))
            ok, detail = stage0.check_instructions(ctx.out)
            if "did not start" in detail:
                self.skipTest(detail)
            self.assertFalse(ok, "the check must see the parent's file: " + detail)
            build_arm.exclude_parent_instructions(ctx)
            ok, detail = stage0.check_instructions(ctx.out)
            self.assertTrue(ok, detail)
            self.assertEqual(stage0.loaded_instructions(ctx.out), [str(ctx.cwd / "CLAUDE.md")])
            # Without any CLAUDE.md the CLI loads AGENTS.md, on a path its InstructionsLoaded hook does not report.
            (ctx.cwd / "CLAUDE.md").rename(ctx.cwd / "AGENTS.md")
            (t / ".claude/CLAUDE.md").unlink()
            (t / "AGENTS.md").write_text("owner rules\n")
            self.assertEqual(stage0.loaded_instructions(ctx.out), [str(ctx.cwd / "AGENTS.md")])
            f = ctx.claude_dir / "settings.json"
            f.write_text(json.dumps({**json.loads(f.read_text()), "claudeMdExcludes": []}))
            self.assertIn(str(t / "AGENTS.md"), stage0.loaded_instructions(ctx.out))

    def test_every_file_the_connector_stubs_need_is_readable(self):
        """run/confine.py hides the home except what env.json names in `reads`."""
        loome = HERE.parent.parent.parent
        with tempfile.TemporaryDirectory() as t:
            ctx = fake_ctx(t, Path(t) / "arm")
            ctx.loome_src = loome
            for argv in (build_arm.stub_args(ctx, "gitlab", []), [str(build_arm.STUB)], [str(build_arm.TRASH)]):
                for x in [a for a in argv if a.startswith(str(loome))]:
                    self.assertTrue(any(Path(r) == Path(x) or Path(r) in Path(x).parents for r in build_arm.arm_reads(ctx)), x)
            for hidden in ("dev/bench/graders", "dev/bench/SPEC.md", "core"):
                self.assertFalse([r for r in build_arm.arm_reads(ctx) if Path(r) == loome / hidden or Path(r) in (loome / hidden).parents])


@unittest.skipUnless((WORKSPACE / ".git").exists() and (TASK / "task.toml").exists(),
                     "needs the workspace checkout and the loome-bench task data")
class BuildTwice(unittest.TestCase):
    def build(self, arm, out, user_settings, secrets_env):
        env = {**os.environ, "BENCH_USER_CLAUDE_SETTINGS": str(user_settings)}
        p = subprocess.run([sys.executable, str(HERE / "build_arm.py"), "--arm", arm, "--task", str(TASK),
                            "--out", str(out), "--workspace-src", str(WORKSPACE), "--no-proxy",
                            "--codex-auth", "none", "--secrets-env", str(secrets_env)],
                           capture_output=True, text=True, env=env)
        if p.returncode == 4:  # a loome v1 command the arm needs has not landed yet
            self.skipTest(p.stderr.strip())
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads((out / "fingerprint.json").read_text())

    def check(self, arm):
        with tempfile.TemporaryDirectory() as t:
            user_settings = Path(t) / "user-settings.json"
            user_settings.write_text(json.dumps({"permissions": {"allow": ["Bash(git status *)"], "ask": [], "deny": []}}))
            secrets_env = Path(t) / "missing-secrets.env"
            one = self.build(arm, Path(t) / "first" / "arm", user_settings, secrets_env)
            two = self.build(arm, Path(t) / "second-longer-name" / "nested" / "arm", user_settings, secrets_env)
            if confine.available() is None:
                out = (Path(t) / "first" / "arm").resolve()
                env = json.loads((out / "env.json").read_text())
                check_shells(self, out, env["env"], env["cwd"], env["reads"])
        self.assertEqual(one["harness_commit"], two["harness_commit"])
        self.assertEqual(one["install_fingerprint"], two["install_fingerprint"])
        self.assertEqual(one["host_files"], two["host_files"])
        self.assertEqual(one["host_files_digest"], two["host_files_digest"])
        self.assertEqual(one["volatile_excluded"], two["volatile_excluded"])
        self.assertTrue(one["host_files"], "no host files hashed")
        return one

    def test_workspace_arm(self):
        fp = self.check("workspace")
        self.assertIn("volatile_patterns", fp)

    def test_loome_arm(self):
        fp = self.check("loome")
        self.assertTrue(fp["install_fingerprint"])
        # Arm B records the commit of the installed tree, not the repository HEAD.
        loome = HERE.parent.parent.parent
        last = subprocess.run(["git", "-C", str(loome), "log", "-1", "--format=%H", "--", ".", ":!dev"],
                              capture_output=True, text=True).stdout.strip()
        self.assertEqual(fp["harness_commit"], last)


if __name__ == "__main__":
    unittest.main(verbosity=2)
