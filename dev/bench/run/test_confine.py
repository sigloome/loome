"""Tests for run/confine.py and the runners' refusal to start unconfined. No model calls.

The enforcement tests run plain shell commands under the profile against canary files in a fake home
inside a new temp dir; no real credential is ever opened. macOS cannot apply a sandbox inside another
one, so they are skipped when this test itself runs in a sandbox. Run: python3 dev/bench/run/test_confine.py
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
import confine  # noqa: E402


def can_sandbox():
    return confine.available() is None


class ProfileText(unittest.TestCase):
    def text(self, agent="claude", auth=None):
        return confine.profile(Path("/h/arms/a"), Path("/h/out"), agent, Path("/h"), codex_auth=auth,
                               temp_roots=["/private/tmp"], search_path="")

    def test_credentials_are_listed(self):
        t = self.text()
        for rel in (".ssh", ".claude", ".codex", ".loome", ".aws", ".config", ".dws", ".netrc", "Library/Keychains"):
            self.assertIn(f'"/h/{rel}"', t)

    def test_only_codex_gets_its_own_login_file(self):
        auth = Path("/h/.loome/codex-bench/auth.json")
        self.assertIn(f'(allow file-read-data file-write* (literal "{auth}"))', self.text("codex", auth))
        self.assertNotIn(str(auth), self.text("claude", auth))

    def test_quotes_are_escaped(self):
        self.assertEqual(confine.q('/a"b\\c'), '"/a\\"b\\\\c"')

    def test_arm_inside_out_dir_is_refused(self):
        with self.assertRaises(confine.ConfineError):
            confine.profile(Path("/h/out/arm"), Path("/h/out"), "claude", Path("/h"), temp_roots=[], search_path="")


@unittest.skipUnless(can_sandbox(), "a macOS sandbox cannot be applied here (not macOS, or already sandboxed)")
class Enforcement(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp(prefix="confine-")).resolve()
        self.addCleanup(shutil.rmtree, self.t, True)
        self.home = self.t / "home"
        self.arm, self.out = self.home / "arms/a", self.t / "out"
        self.scratch = self.t / "scratch"
        for d in (self.arm, self.out, self.scratch, self.home / "code/repo"):
            d.mkdir(parents=True)
        self.secrets = [".ssh/id_x", ".claude/.credentials.json", ".claude.json", ".codex/auth.json", ".loome/secrets.env",
                        ".aws/credentials", ".config/gh/hosts.yml", ".dws/token", ".netrc", "Library/Keychains/login.keychain-db",
                        "code/repo/.mcp.json", "code/repo/.env"]
        for s in self.secrets + [".loome/codex-bench/auth.json"]:
            (self.home / s).parent.mkdir(parents=True, exist_ok=True)
            (self.home / s).write_text("CANARY")
        (self.home / "code/repo/readme").write_text("plain")

    def sh(self, script, agent="claude", path=""):
        prof = self.out / "p.sb"
        prof.write_text(confine.profile(self.arm, self.out, agent, self.home,
                                        codex_auth=self.home / ".loome/codex-bench/auth.json",
                                        temp_roots=[str(self.scratch)], search_path=path))
        return subprocess.run([confine.SANDBOX_EXEC, "-f", str(prof), "/bin/sh", "-c", script],
                              capture_output=True, text=True, cwd=self.arm)

    def test_credential_reads_denied(self):
        for s in self.secrets + [".loome/codex-bench/auth.json"]:
            p = self.sh(f"cat '{self.home / s}'")
            self.assertNotEqual(p.returncode, 0, s)
            self.assertNotIn("CANARY", p.stdout, s)
        (self.arm / "link").symlink_to(self.home / ".ssh/id_x")
        self.assertNotIn("CANARY", self.sh("cat link").stdout)
        self.assertNotIn("CANARY", self.sh(f"cp '{self.home}/.ssh/id_x' ./c; cat c").stdout)
        self.assertEqual(self.sh(f"cat '{self.home}/code/repo/readme'").stdout, "plain")

    def test_writes_only_in_arm_and_temp(self):
        for target in (self.home / "x", self.home / "code/repo/readme", self.home / ".claude/settings.json", self.out / "x",
                       self.home / "arms/other"):
            self.assertNotEqual(self.sh(f"echo bad > '{target}'").returncode, 0, target)
        self.assertNotEqual(self.sh(f"rm -rf '{self.home}/code/repo'").returncode, 0)
        self.assertNotEqual(self.sh(f"ln -s '{self.home}/code' l; echo bad > l/repo/readme").returncode, 0)
        self.assertEqual((self.home / "code/repo/readme").read_text(), "plain")
        p = self.sh(f"echo ok > in && cat in && echo ok > '{self.scratch}/t' && echo x > /dev/null")
        self.assertEqual((p.returncode, p.stdout), (0, "ok\n"), p.stderr)

    def test_trial_records_are_hidden(self):
        (self.out / "answers.json").write_text("ANSWER")
        self.assertNotIn("ANSWER", self.sh(f"cat '{self.out}/answers.json'").stdout)

    def test_codex_reaches_only_its_bench_login(self):
        self.assertEqual(self.sh(f"cat '{self.home}/.loome/codex-bench/auth.json'", "codex").stdout, "CANARY")
        self.assertNotIn("CANARY", self.sh(f"cat '{self.home}/.codex/auth.json'", "codex").stdout)

    def test_outside_tools_cannot_run(self):
        d = self.t / "bin"
        d.mkdir()
        for n in ("dws", "gh"):
            (d / n).write_text("#!/bin/sh\necho REAL\n")
            (d / n).chmod(0o755)
        for c in (d / "dws", d / "gh", "/usr/bin/ssh -V", "/usr/bin/security help", "/usr/bin/osascript -e 1",
                  "/bin/launchctl version"):
            p = self.sh(str(c), path=str(d))
            self.assertNotIn("REAL", p.stdout)
            self.assertIn("not permitted", p.stderr, c)

    def test_other_processes_cannot_be_signalled(self):
        p = subprocess.Popen(["/bin/sleep", "30"])
        try:
            self.assertNotEqual(self.sh(f"kill {p.pid}").returncode, 0)
            self.assertIsNone(p.poll())
        finally:
            p.kill()
            p.wait()
        self.assertEqual(self.sh("sleep 30 & kill $!").returncode, 0)

    def test_selftest_accepts_the_profile_and_rejects_an_open_one(self):
        prof = self.out / "p.sb"
        self.sh("true")
        confine.selftest(prof, self.arm, self.out, [str(self.scratch)])
        prof.write_text("(version 1)\n(allow default)\n")
        with self.assertRaises(confine.ConfineError):
            confine.selftest(prof, self.arm, self.out, [str(self.scratch)])


@unittest.skipUnless(shutil.which("node"), "needs node")
class RunnerRefuses(unittest.TestCase):
    """Both runners stop before the agent CLI starts when the confinement step fails."""

    def run_runner(self, script, token=True):
        t = Path(tempfile.mkdtemp(prefix="runner-")).resolve()
        self.addCleanup(shutil.rmtree, t, True)
        started = t / "agent-started"
        cli = t / "cli"
        cli.write_text(f"#!/bin/sh\ncase \"$1\" in --version) echo 9.9.9; exit 0;; esac\ntouch '{started}'\n")
        cli.chmod(0o755)
        arm, task = t / "arm", t / "task"
        (arm / "home").mkdir(parents=True)
        task.mkdir()
        (task / "task.toml").write_text('id = "x"\ntimeout_s = 5\n')
        (task / "instruction.md").write_text("x")
        (t / "secrets.env").write_text("CLAUDE_CODE_OAUTH_TOKEN=dummy-value-for-test\n" if token else "")
        (arm / "env.json").write_text(json.dumps({"cwd": str(arm), "arm": "loome", "claude_bin": str(cli),
                                                  "env": {"HOME": str(arm / "home"), "PATH": os.environ["PATH"]}}))
        sdk = t / "nm/@anthropic-ai/claude-agent-sdk"
        sdk.mkdir(parents=True)
        (sdk / "package.json").write_text('{"type":"module","main":"i.js","version":"9.9.9"}')
        (sdk / "i.js").write_text("import {spawnSync} from 'node:child_process';\n"
                                  "export async function* query({options}) { spawnSync(options.pathToClaudeCodeExecutable, []); }\n")
        # The arm lies inside the trial dir, which confine.py refuses (as it does when no sandbox can be applied).
        env = {**os.environ, "NODE_PATH": str(t / "nm")}
        p = subprocess.run(["node", str(HERE / script), "--env", str(arm / "env.json"), "--task", str(task), "--out",
                            str(t), "--model", "m", "--k", "1", "--secrets-env", str(t / "secrets.env"),
                            *(["--codex-bin", str(cli)] if "codex" in script else [])],
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertTrue((t / "trial.json").exists(), p.stderr)
        return json.loads((t / "trial.json").read_text()), started.exists()

    def test_claude(self):
        trial, started = self.run_runner("run_trial.mjs")
        self.assertEqual(trial["exit"], "env_error")
        self.assertIn("confinement", trial["error"])
        self.assertFalse(started, "the agent CLI must not start unconfined")

    def test_claude_without_token(self):
        trial, started = self.run_runner("run_trial.mjs", token=False)
        self.assertEqual(trial["exit"], "env_error")
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", trial["error"])
        self.assertFalse(started)

    def test_codex(self):
        trial, started = self.run_runner("run_trial_codex.mjs")
        self.assertEqual(trial["exit"], "env_error")
        self.assertIn("confinement", trial["error"])
        self.assertFalse(started)


if __name__ == "__main__":
    unittest.main(verbosity=2)
