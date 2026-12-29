"""Tests for the Antigravity runner and quota reader (IN-3fbe9580, subtask S4)."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from core.runner.port import RunnerRequest  # noqa: E402
from core.runner.quota import discover_readers  # noqa: E402


def _load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


agy_runner = _load("adapters/antigravity/runner/agy_runner.py", "loome_agy_runner")

USAGE = {
    "status": "SUCCESS",
    "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.635,
             "reset_time": "2026-12-08T05:58:48Z"},
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.99,
             "reset_time": "1970-01-01T00:00:00Z"},
        ]},
        {"name": "Claude and GPT models", "buckets": [
            {"id": "cg-weekly", "window": "weekly", "remaining_fraction": 0.1,
             "reset_time": "2026-12-08T05:58:48Z"},
        ]},
    ]}},
}


class AgyRunnerTest(unittest.TestCase):
    def test_startup_unavailable_is_structural(self):
        """IT-5c37d79f.AC3 Distinguish a service code from ordinary message text."""
        out = json.dumps({"status": "ERROR", "error": {"code": "UNAVAILABLE"}})
        self.assertEqual(agy_runner.parse_json(out, 1).error_code, "service_unavailable")
        out = json.dumps({"status": "ERROR", "error": {"message": "UNAVAILABLE"}})
        self.assertEqual(agy_runner.parse_json(out, 1).error_code, "")

    def test_sandbox_honors_d_be9db1ee_and_preserves_request_review(self):
        # D-be9db1ee: do not enable agy --sandbox / enableTerminalSandbox by default, even when
        # RunnerRequest.sandbox=True; still override permissive toolPermission with request-review,
        # and only pass --sandbox when explicitly opted-in via settings.enableTerminalSandbox=True.
        r = agy_runner.AgyRunner()
        settings = {"enableTerminalSandbox": False, "toolPermission": "always-proceed", "theme": "dark"}
        req = RunnerRequest(prompt="edit", cwd=Path("/w"), settings=settings, sandbox=True, write_access=True)
        for argv in [r.build_argv(req), r.build_resume_argv("s", "resume", req)]:
            self.assertNotIn("--sandbox", argv)
            self.assertEqual(json.loads(argv[argv.index("--settings") + 1]),
                             {"enableTerminalSandbox": False, "toolPermission": "request-review", "theme": "dark"})
        self.assertIs(settings["enableTerminalSandbox"], False)
        self.assertNotIn("--sandbox", r.build_argv(RunnerRequest(prompt="hi", cwd=Path("/w"))))
        # Explicit opt-in via settings.enableTerminalSandbox=True still passes --sandbox.
        opted = RunnerRequest(prompt="edit", cwd=Path("/w"), settings={"enableTerminalSandbox": True}, write_access=True)
        opted_argv = r.build_argv(opted)
        self.assertIn("--sandbox", opted_argv)
        self.assertIs(json.loads(opted_argv[opted_argv.index("--settings") + 1])["enableTerminalSandbox"], True)

    def test_unsupported_constraints_never_produce_an_argv(self):
        r = agy_runner.AgyRunner()
        for fields in [
            {"tools": ("Read",)},
            {"tools": ("Read",), "write_access": False},
            {"tools": ("read_file",), "write_access": False},
            {"tools": r.read_only_tools, "write_access": True},
            {"allowed_tools": ("Read",)},
        ]:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                r.build_argv(RunnerRequest(prompt="inspect", cwd=Path("/w"), **fields))

    def test_read_only_mode_uses_plan_and_deny_rules_without_sandbox_or_disable_slash(self):
        from unittest import mock

        r = agy_runner.AgyRunner()
        self.assertIs(r.supports_read_only, True)
        self.assertTrue(r.read_only_tools)
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            cli_settings = fake_home / ".gemini" / "antigravity-cli" / "settings.json"
            cli_settings.parent.mkdir(parents=True)
            cli_settings.write_text(json.dumps({
                "permissions": {
                    "allow": ["command(python3)", "read_file(/Users/someone/.loome)"],
                    "deny": ["read_file(/user/private.key)", "command(git push --force)"],
                },
            }))
            settings = {
                "toolPermission": "always-proceed",
                "agentMode": "auto",
                "permissions": {"allow": ["command(python3)"], "deny": ["custom(*)"]},
            }
            with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
                resolved_home = fake_home.resolve()
                sensitive_deny = []
                for rel in agy_runner._READ_ONLY_SENSITIVE_HOME_PATHS:
                    for base in (fake_home, resolved_home):
                        rule = f"read_file({base / rel})"
                        if rule not in sensitive_deny:
                            sensitive_deny.append(rule)
                expected_deny = [
                    "custom(*)",
                    "read_file(/user/private.key)",
                    "command(git push --force)",
                    "command(regex:.*)",
                    "command(*)",
                    "write_file(*)",
                    "mcp(*)",
                    "read_url(*)",
                    *sensitive_deny,
                ]
                for tools in ((), r.read_only_tools):
                    with self.subTest(tools=tools):
                        req = RunnerRequest(
                            prompt="review", cwd=Path("/w"), tools=tools, write_access=False,
                            sandbox=True, restricted=True, disable_slash_commands=True, settings=settings,
                        )
                        for argv in (r.build_argv(req, binary="/bin/agy"),
                                     r.build_resume_argv("conv-ro", "continue", req, binary="/bin/agy")):
                            self.assertEqual(argv[argv.index("--mode") + 1], "plan")
                            # D-be9db1ee: no --sandbox / enableTerminalSandbox by default; no --disable-slash-commands
                            # alongside --mode plan (agy 1.6.1 warns --mode plan has no effect when slash commands are disabled).
                            self.assertNotIn("--sandbox", argv)
                            self.assertNotIn("--disable-slash-commands", argv)
                            self.assertNotIn("--dangerously-skip-permissions", argv)
                            parsed_settings = json.loads(argv[argv.index("--settings") + 1])
                            self.assertNotIn("enableTerminalSandbox", parsed_settings)
                            self.assertEqual(parsed_settings["toolPermission"], "request-review")
                            self.assertEqual(parsed_settings["agentMode"], "plan")
                            self.assertEqual(parsed_settings["permissions"]["allow"], [])
                            self.assertEqual(parsed_settings["permissions"]["deny"], expected_deny)
                # slash_command must be rejected when write_access=False (cannot pass --disable-slash-commands with --mode plan).
                with self.assertRaises(agy_runner.UnsupportedRequest):
                    r.build_argv(RunnerRequest(prompt="review", cwd=Path("/w"), write_access=False, slash_command="/plan"))
                with self.assertRaises(agy_runner.UnsupportedRequest):
                    r.build_resume_argv(
                        "conv-ro", "continue",
                        RunnerRequest(prompt="review", cwd=Path("/w"), write_access=False, slash_command="/plan"),
                    )
        self.assertEqual(settings["agentMode"], "auto")
        self.assertEqual(settings["permissions"]["allow"], ["command(python3)"])
        self.assertEqual(settings["permissions"]["deny"], ["custom(*)"])

    def test_read_only_allow_whitelist_and_symlink_sensitive_deny(self):
        """[IN-a10dc3fe] Enforce safe read_file allowlist, restricted isolation, and symlink-safe sensitive denies."""
        from unittest import mock

        r = agy_runner.AgyRunner()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            loome_dir = fake_home / ".loome"
            loome_dir.mkdir(parents=True)
            real_secrets = root / "outside" / "real_secrets.env"
            real_secrets.parent.mkdir(parents=True)
            real_secrets.write_text("SECRET=1\n", encoding="utf-8")
            (loome_dir / "secrets.env").symlink_to(real_secrets)

            real_ssh = root / "outside" / "real_ssh"
            real_ssh.mkdir(parents=True)
            (fake_home / ".ssh").symlink_to(real_ssh)

            proj_dir = root / "proj"
            proj_dir.mkdir()
            link_to_proj = root / "proj-link"
            link_to_proj.symlink_to(proj_dir)
            link_to_home = root / "home-link"
            link_to_home.symlink_to(fake_home)
            link_to_ancestor = root / "ancestor-link"
            link_to_ancestor.symlink_to(fake_home.parent)
            dirty_target = root / "dirty)dir"
            dirty_target.mkdir()
            link_to_dirty = root / "dirty-link"
            link_to_dirty.symlink_to(dirty_target)
            wildcard_target = root / "wild*dir"
            wildcard_target.mkdir()
            link_to_wildcard = root / "wild-link"
            link_to_wildcard.symlink_to(wildcard_target)

            cli_settings = fake_home / ".gemini" / "antigravity-cli" / "settings.json"
            cli_settings.parent.mkdir(parents=True)
            cli_settings.write_text(json.dumps({
                "permissions": {
                    "allow": [
                        "command(python3)",
                        "write_file(/tmp/out)",
                        "mcp(gitlab/get_issue)",
                        "read_url(example.com)",
                        "read_file(/)",
                        f"read_file({fake_home})",
                        f"read_file({fake_home.resolve()})",
                        f"read_file({fake_home.parent})",
                        f"read_file({loome_dir / '..'})",
                        f"read_file({link_to_home})",
                        f"read_file({link_to_ancestor})",
                        "read_file(.loome)",
                        "read_file(./sub)",
                        "read_file(../other)",
                        "read_file(~/.loome)",
                        "read_file(~)",
                        "read_file()",
                        "read_file(*)",
                        f"read_file({proj_dir}/*)",
                        f"read_file({proj_dir}/?)",
                        f"read_file({proj_dir}/[ab])",
                        "read_file(regex:.*)",
                        "read_file(/tmp/a)command(sh)",
                        "read_file(/tmp/a(b)",
                        "read_file(/tmp/a\x00b)",
                        "read_file(/tmp/a\x01b)",
                        "read_file(/tmp/a\rb)",
                        "read_file(/tmp/a\nb)",
                        "read_file(/tmp/a\x7fb)",
                        f"read_file({link_to_dirty})",
                        f"read_file({link_to_wildcard})",
                        f"read_file({fake_home / '.ssh'})",
                        f"read_file({fake_home / '.ssh' / 'id_rsa'})",
                        f"read_file({fake_home / '.loome' / 'secrets.env'})",
                        f"read_file({real_secrets})",
                        f"read_file({real_ssh})",
                        f"read_file({loome_dir})",
                        f"read_file({link_to_proj})",
                    ],
                },
            }), encoding="utf-8")

            req = RunnerRequest(
                prompt="review",
                cwd=proj_dir,
                write_access=False,
                restricted=False,
                settings={"permissions": {"allow": [f"read_file({proj_dir}/sub/../docs)", f"read_file({loome_dir})"]}},
            )
            with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
                argv = r.build_argv(req, binary="/bin/agy")
            parsed = json.loads(argv[argv.index("--settings") + 1])
            self.assertEqual(parsed["permissions"]["allow"], [
                f"read_file({(proj_dir / 'docs').resolve()})",
                f"read_file({loome_dir.resolve()})",
                f"read_file({proj_dir.resolve()})",
            ])
            deny = set(parsed["permissions"]["deny"])
            self.assertIn(f"read_file({fake_home / '.loome' / 'secrets.env'})", deny)
            self.assertIn(f"read_file({fake_home.resolve() / '.loome' / 'secrets.env'})", deny)
            self.assertIn(f"read_file({real_secrets.resolve()})", deny)
            self.assertIn(f"read_file({fake_home / '.ssh'})", deny)
            self.assertIn(f"read_file({fake_home.resolve() / '.ssh'})", deny)
            self.assertIn(f"read_file({real_ssh.resolve()})", deny)

            # restricted=True must keep permissions.allow == [] even with valid user/caller allow rules.
            restricted_req = RunnerRequest(
                prompt="review",
                cwd=proj_dir,
                write_access=False,
                restricted=True,
                settings={"permissions": {"allow": [f"read_file({proj_dir})"]}},
            )
            with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
                restricted_argv = r.build_argv(restricted_req, binary="/bin/agy")
            restricted_parsed = json.loads(restricted_argv[restricted_argv.index("--settings") + 1])
            self.assertEqual(restricted_parsed["permissions"]["allow"], [])

            # Symlinked HOME must still block HOME/sensitive paths and allow safe subtrees.
            sym_home = root / "sym-home"
            sym_home.symlink_to(fake_home)
            with mock.patch.dict(os.environ, {"HOME": str(sym_home)}):
                sym_argv = r.build_argv(req, binary="/bin/agy")
            sym_parsed = json.loads(sym_argv[sym_argv.index("--settings") + 1])
            self.assertEqual(sym_parsed["permissions"]["allow"], [
                f"read_file({(proj_dir / 'docs').resolve()})",
                f"read_file({loome_dir.resolve()})",
                f"read_file({proj_dir.resolve()})",
            ])
            sym_deny = set(sym_parsed["permissions"]["deny"])
            self.assertIn(f"read_file({sym_home / '.ssh'})", sym_deny)
            self.assertIn(f"read_file({fake_home.resolve() / '.ssh'})", sym_deny)
            self.assertIn(f"read_file({real_ssh.resolve()})", sym_deny)

            # Symlinked allow + deny must emit resolved deny targets and exclude them from allow.
            real_proj = root / "real_proj"
            (real_proj / "secret").mkdir(parents=True)
            (real_proj / "caller_secret").mkdir(parents=True)
            link_proj = root / "link_proj"
            link_proj.symlink_to(real_proj)
            cli_settings.write_text(json.dumps({
                "permissions": {
                    "allow": [
                        f"read_file({link_proj})",
                        f"read_file({link_proj / 'secret'})",
                        f"read_file({link_proj / 'secret' / 'key'})",
                        f"read_file({link_proj / 'caller_secret'})",
                    ],
                    "deny": [f"read_file({link_proj / 'secret'})"],
                },
            }), encoding="utf-8")
            deny_req = RunnerRequest(
                prompt="review",
                cwd=proj_dir,
                write_access=False,
                restricted=False,
                settings={"permissions": {
                    "allow": [f"read_file({link_proj / 'caller_secret'})"],
                    "deny": [f"read_file({link_proj / 'caller_secret'})"],
                }},
            )
            with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
                deny_argv = r.build_argv(deny_req, binary="/bin/agy")
            deny_parsed = json.loads(deny_argv[deny_argv.index("--settings") + 1])
            self.assertEqual(deny_parsed["permissions"]["allow"], [f"read_file({real_proj.resolve()})"])
            self.assertIn(f"read_file({link_proj / 'secret'})", deny_parsed["permissions"]["deny"])
            self.assertIn(f"read_file({(real_proj / 'secret').resolve()})", deny_parsed["permissions"]["deny"])
            self.assertIn(f"read_file({link_proj / 'caller_secret'})", deny_parsed["permissions"]["deny"])
            self.assertIn(f"read_file({(real_proj / 'caller_secret').resolve()})", deny_parsed["permissions"]["deny"])

            # Malformed settings.json and non-list permissions.allow must not crash or leak.
            for bad_content in ("{not json", json.dumps({"permissions": {"allow": f"read_file({proj_dir})"}})):
                cli_settings.write_text(bad_content, encoding="utf-8")
                with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
                    bad_argv = r.build_argv(req, binary="/bin/agy")
                bad_parsed = json.loads(bad_argv[bad_argv.index("--settings") + 1])
                self.assertEqual(bad_parsed["permissions"]["allow"], [
                    f"read_file({(proj_dir / 'docs').resolve()})",
                    f"read_file({loome_dir.resolve()})",
                ])

    def test_binary_job_env_and_preflight(self):
        from unittest import mock

        r = agy_runner.AgyRunner()
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            bin_dir = fake_home / "bin"
            bin_dir.mkdir(parents=True)
            fake_bin = bin_dir / "agy"
            fake_bin.write_text("#!/bin/sh\nexit 0\n")
            fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IEXEC)
            with mock.patch.dict(os.environ, {"LOOME_AGY_BIN": str(fake_bin), "PATH": ""}):
                self.assertEqual(r.binary(), str(fake_bin))
                self.assertEqual(r.job_env(), {"LOOME_AGY_BIN": str(fake_bin.resolve())})
                self.assertTrue(r.preflight(RunnerRequest(prompt="p", cwd=Path(tmp))).ok)
                self.assertEqual(r.build_argv(RunnerRequest(prompt="hi", cwd=Path(tmp)))[0], str(fake_bin))
            # Tilde path in LOOME_AGY_BIN expands HOME in both job_env() and preflight().
            with mock.patch.dict(os.environ, {"HOME": str(fake_home), "LOOME_AGY_BIN": "~/bin/agy", "PATH": ""}):
                self.assertEqual(r.job_env(), {"LOOME_AGY_BIN": str(fake_bin.resolve())})
                self.assertTrue(r.preflight(RunnerRequest(prompt="p", cwd=Path(tmp))).ok)
            # Bare binary name resolves via PATH (not CWD).
            with mock.patch.dict(os.environ, {"LOOME_AGY_BIN": "agy", "PATH": str(bin_dir)}):
                self.assertTrue(r.preflight(RunnerRequest(prompt="p", cwd=Path(tmp))).ok)
                self.assertEqual(r.job_env(), {"LOOME_AGY_BIN": str(fake_bin.resolve())})
            cwd_before = os.getcwd()
            try:
                os.chdir(bin_dir)
                with mock.patch.dict(os.environ, {"LOOME_AGY_BIN": "agy", "PATH": ""}):
                    pf = r.preflight(RunnerRequest(prompt="p", cwd=bin_dir))
                    self.assertEqual((pf.ok, pf.kind, pf.cause), (False, "config", "binary_missing"))
                    self.assertEqual(r.job_env(), {})
            finally:
                os.chdir(cwd_before)
            missing = Path(tmp) / "missing-agy"
            with mock.patch.dict(os.environ, {"LOOME_AGY_BIN": str(missing), "PATH": ""}):
                pf = r.preflight(RunnerRequest(prompt="p", cwd=Path(tmp)))
                self.assertEqual((pf.ok, pf.kind, pf.cause), (False, "config", "binary_missing"))
            with mock.patch.dict(os.environ, {"LOOME_AGY_BIN": "", "PATH": ""}):
                pf = r.preflight(RunnerRequest(prompt="p", cwd=Path(tmp)))
                self.assertEqual((pf.ok, pf.kind, pf.cause), (False, "config", "binary_missing"))
                self.assertEqual(r.job_env(), {})

    def test_argv_new_and_resume(self):
        r = agy_runner.AgyRunner()
        req = RunnerRequest(prompt="hi", cwd=Path("/w"), model="gemini-x", add_dirs=(Path("/a"),), timeout=90)
        argv = r.build_argv(req, binary="/bin/agy")
        # agy 1.5.26: -p takes the prompt as its own value, and --print-timeout is a Go duration.
        self.assertEqual(argv[:4], ["/bin/agy", "-p=hi", "--output-format", "json"])
        self.assertIn("--model", argv)
        self.assertNotIn("--conversation", argv)
        self.assertNotIn("hi", argv)
        self.assertEqual(argv[argv.index("--add-dir") + 1], "/a")
        self.assertEqual(argv[argv.index("--print-timeout") + 1], "90s")
        dashed = r.build_argv(RunnerRequest(prompt="--not a flag\nsecond line", cwd=Path("/w")), binary="agy")
        self.assertEqual(dashed[1], "-p=--not a flag\nsecond line")
        resumed = r.build_argv(RunnerRequest(prompt="go on", cwd=Path("/w"), model="gemini-x",
                                             add_dirs=(Path("/a"),), timeout=90, resume_session_id="c-1"))
        self.assertEqual(resumed[resumed.index("--conversation") + 1], "c-1")
        self.assertEqual(resumed[resumed.index("--model") + 1], "gemini-x")
        self.assertEqual(resumed[resumed.index("--add-dir") + 1], "/a")
        self.assertEqual(r.build_resume_argv("c-1", "go on", req), resumed)
        # Model IDs carry effort suffix directly (e.g. gemini-4-hydrogen-medium); never emit --effort,
        # and ignore whitespace-only model strings.
        hy_argv = r.build_argv(RunnerRequest(prompt="hi", cwd=Path("/w"), model=" gemini-4-hydrogen-medium "),
                               binary="/bin/agy")
        self.assertEqual(hy_argv[hy_argv.index("--model") + 1], "gemini-4-hydrogen-medium")
        self.assertNotIn("--effort", hy_argv)
        blank_argv = r.build_argv(RunnerRequest(prompt="hi", cwd=Path("/w"), model="   "), binary="/bin/agy")
        self.assertNotIn("--model", blank_argv)
        self.assertNotIn("--effort", blank_argv)

    def test_startup_invalid_model_and_transport_errors(self):
        # Exact run-20261223040118-714b5a regression: startup loadCodeAssist/FetchAvailableModels EOF
        # leaves agy's model catalog empty, so agy omits "Available models:" -> transient_network.
        transient_payload = json.dumps({
            "conversation_id": "",
            "status": "ERROR",
            "response": "",
            "error": (
                'invalid model selection (--model "gemini-4-hydrogen-medium" --effort ""): '
                "model gemini-4-hydrogen-medium is not recognized as a known model or custom model in settings"
            ),
            "duration_seconds": 0,
            "num_turns": 0,
            "usage": {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0, "total_tokens": 0},
            "finished_reason": "error",
        })
        res_transient = agy_runner.parse_json(transient_payload, exit_code=1)
        self.assertEqual((res_transient.status, res_transient.is_error, res_transient.error_code),
                         ("failed", True, "transient_network"))

        # Populated model catalog with an unknown model -> model_not_found.
        missing_payload = json.dumps({
            "conversation_id": "",
            "status": "ERROR",
            "response": "",
            "error": (
                'invalid model selection (--model "does-not-exist" --effort ""): '
                "model does-not-exist is not recognized as a known model or custom model in settings\n"
                "Available models:\n  Gemini Neon (High)\n  Gemini Hydrogen (Medium)"
            ),
            "duration_seconds": 0,
            "num_turns": 0,
            "usage": {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0, "total_tokens": 0},
            "finished_reason": "error",
        })
        res_missing = agy_runner.parse_json(missing_payload, exit_code=1)
        self.assertEqual((res_missing.status, res_missing.is_error, res_missing.error_code),
                         ("failed", True, "model_not_found"))

        # Explicit --effort rejection -> unsupported_model.
        effort_payload = json.dumps({
            "conversation_id": "",
            "status": "ERROR",
            "response": "",
            "error": (
                'invalid model selection (--model "gemini-4-hydrogen" --effort "medium"): '
                '--effort is not supported for model "gemini-4-hydrogen"'
            ),
        })
        res_effort = agy_runner.parse_json(effort_payload, exit_code=1)
        self.assertEqual((res_effort.status, res_effort.error_code), ("failed", "unsupported_model"))

        # Startup HTTP/TLS EOF errors in JSON and stderr -> transient_network.
        elig_eof = (
            'Eligibility check failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": EOF'
        )
        self.assertEqual(
            agy_runner.parse_json(json.dumps({"status": "ERROR", "error": elig_eof}), exit_code=1).error_code,
            "transient_network",
        )
        self.assertEqual(
            agy_runner.parse_json(
                json.dumps({"status": "ERROR", "error": "net/http: TLS handshake timeout"}), exit_code=1
            ).error_code,
            "transient_network",
        )
        r = agy_runner.AgyRunner()
        self.assertEqual(r.parse_error_stream(f"error: {elig_eof}"), "transient_network")
        self.assertEqual(
            r.parse_error_stream(
                'error: invalid model selection (--model "gemini-4-hydrogen-medium" --effort ""): '
                "model gemini-4-hydrogen-medium is not recognized as a known model or custom model in settings"
            ),
            "transient_network",
        )
        self.assertEqual(
            r.parse_error_stream(
                'error: invalid model selection (--model "does-not-exist" --effort ""): '
                "model does-not-exist is not recognized as a known model or custom model in settings\n"
                "Available models:\n  Gemini Hydrogen (Medium)"
            ),
            "model_not_found",
        )
        # Ordinary free text mentioning model recognition without CLI prefix must stay uncoded.
        self.assertEqual(
            agy_runner.parse_json(
                json.dumps({"status": "ERROR", "error": "model foo is not recognized as a known model or custom model in settings"}),
                exit_code=1,
            ).error_code,
            "",
        )
        # Dict error with unknown code still classifies invalid model selection message.
        self.assertEqual(
            agy_runner.parse_json(
                json.dumps({
                    "status": "ERROR",
                    "error": {
                        "code": "UNKNOWN",
                        "message": (
                            'invalid model selection (--model "gemini-4-hydrogen-medium" --effort ""): '
                            "model gemini-4-hydrogen-medium is not recognized as a known model or custom model in settings"
                        ),
                    },
                }),
                exit_code=1,
            ).error_code,
            "transient_network",
        )
        # Unrecognized invalid model selection detail returns "" instead of misclassifying.
        self.assertEqual(
            agy_runner.parse_json(
                json.dumps({"status": "ERROR", "error": 'invalid model selection (--model "x" --effort ""): other error'}),
                exit_code=1,
            ).error_code,
            "",
        )
        # Precedence & multi-line stderr: populated model_not_found beats coincidental HTTP EOF,
        # unprefixed line 2+ invalid model selection matches, and --effort rejection works on stderr.
        self.assertEqual(
            r.parse_error_stream(
                'warning: Get "https://www.googleapis.com/oauth2/v2/userinfo": EOF\n'
                'invalid model selection (--model "does-not-exist" --effort ""): '
                "model does-not-exist is not recognized as a known model or custom model in settings\n"
                "Available models:\n  Gemini Hydrogen (Medium)"
            ),
            "model_not_found",
        )
        self.assertEqual(
            r.parse_error_stream(
                'warning: startup log\n'
                'invalid model selection (--model "gemini-4-hydrogen" --effort "medium"): '
                '--effort is not supported for model "gemini-4-hydrogen"'
            ),
            "unsupported_model",
        )

    def test_stream_drop_and_agent_interruption_classified_as_transient_network(self):
        """[WI-83e4191b] Exact run-20261228105901-e0dce7 stream-loss error maps to transient_network."""
        stream_err = (
            "the connection to the agent was interrupted before the response finished: "
            "conversation update stream lost: subscriber fell behind updates, stalled for 7s"
        )
        # Exact JSON shape from run-20261228105901-e0dce7: session_id + partial response + exit_code=1.
        payload = json.dumps({
            "conversation_id": "20bb842c-acb7-4961-866e-3a8267ee6e29",
            "status": "ERROR",
            "response": "Waiting for the vitest run to finish.",
            "error": stream_err,
            "usage": {"input_tokens": 100, "output_tokens": 20},
        })
        res = agy_runner.parse_json(payload, exit_code=1)
        self.assertEqual(
            (res.status, res.is_error, res.error_code, res.exit_code, res.session_id, res.text),
            ("failed", True, "transient_network", 1, "20bb842c-acb7-4961-866e-3a8267ee6e29",
             "Waiting for the vitest run to finish."),
        )

        # Dict error with non-mapped code (UNKNOWN / INTERNAL) still classifies via message.
        for code in ("UNKNOWN", "INTERNAL"):
            dict_res = agy_runner.parse_json(json.dumps({
                "conversation_id": "c-stream",
                "status": "ERROR",
                "error": {"code": code, "message": stream_err},
            }), exit_code=1)
            self.assertEqual(dict_res.error_code, "transient_network")

        # Standalone inner phrase and outer prefix with a different inner cause on JSON and stderr.
        r = agy_runner.AgyRunner()
        for msg in (
            "conversation update stream lost: subscriber fell behind updates, stalled for 12s",
            "the connection to the agent was interrupted before the response finished: unexpected close",
        ):
            self.assertEqual(
                agy_runner.parse_json(json.dumps({"status": "ERROR", "error": msg}), exit_code=1).error_code,
                "transient_network",
            )
            self.assertEqual(r.parse_error_stream(msg), "transient_network")

        # Structured quota, config, and populated model_not_found errors still take precedence.
        quota_res = agy_runner.parse_json(json.dumps({
            "status": "RESOURCE_EXHAUSTED",
            "error": {"message": stream_err},
        }), exit_code=1)
        self.assertEqual(quota_res.status, "quota")
        for svc_code, expected in (
            ("UNAUTHENTICATED", "logged_out"),
            ("PERMISSION_DENIED", "auth_error"),
            ("BILLING_ERROR", "billing_error"),
        ):
            svc_res = agy_runner.parse_json(json.dumps({
                "status": "ERROR",
                "error": {"code": svc_code, "message": stream_err},
            }), exit_code=1)
            self.assertEqual(svc_res.error_code, expected)
        model_res = agy_runner.parse_json(json.dumps({
            "status": "ERROR",
            "error": (
                f"{stream_err}\n"
                'invalid model selection (--model "bad" --effort ""): '
                "model bad is not recognized as a known model or custom model in settings\n"
                "Available models:\n  Gemini Helium (Medium)"
            ),
        }), exit_code=1)
        self.assertEqual(model_res.error_code, "model_not_found")

        # Unrelated free text without exact CLI transport phrases stays uncoded.
        for unrelated in ("subscriber stalled", "the connection failed", "update interrupted"):
            self.assertEqual(
                agy_runner.parse_json(json.dumps({"status": "ERROR", "error": unrelated}), exit_code=1).error_code,
                "",
            )
            self.assertEqual(r.parse_error_stream(unrelated), "")

    def test_parse_success(self):
        out = json.dumps({"conversation_id": "c-9", "status": "SUCCESS", "response": "done!",
                          "usage": {"input_tokens": 3}})
        res = agy_runner.AgyRunner().parse_output("noise\n" + out, exit_code=0)
        self.assertEqual((res.text, res.session_id, res.status, res.is_error), ("done!", "c-9", "done", False))
        self.assertEqual(res.usage, {"input_tokens": 3})

    def test_parse_quota_structural(self):
        out = json.dumps({"conversation_id": "c-9", "status": "RESOURCE_EXHAUSTED",
                          "error": {"message": "x", "reset_time": "2026-12-03T00:00:00Z"}})
        res = agy_runner.parse_json(out, exit_code=1)
        self.assertEqual((res.status, res.session_id, res.resume_after), ("quota", "c-9", "2026-12-03T00:00:00Z"))

    def test_parse_quota_hardened_variants_and_session_keys(self):
        # HTTP 429 numeric code under lowercase status="error" with resets_in_seconds and window_minutes.
        out_429 = json.dumps({
            "conversationId": "conv-429",
            "status": "error",
            "error": {"code": 429, "message": "throttled", "resets_in_seconds": 180, "window_minutes": 300},
        })
        res_429 = agy_runner.parse_json(out_429, exit_code=1)
        self.assertEqual((res_429.status, res_429.session_id, res_429.quota_window), ("quota", "conv-429", "5h"))
        self.assertIsNotNone(res_429.resume_after)

        # Nested gRPC details ErrorInfo reason + metadata.quotaResetDelay + rateLimitType.
        out_grpc = json.dumps({
            "session_id": "sess-grpc",
            "status": "error",
            "error": {
                "status": "FAILED_PRECONDITION",
                "message": "upstream",
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                        "reason": "QUOTA_EXCEEDED",
                        "metadata": {"quotaResetDelay": "2h30m", "rateLimitType": "seven_day_opus"},
                    }
                ],
            },
        })
        res_grpc = agy_runner.parse_json(out_grpc, exit_code=1)
        self.assertEqual((res_grpc.status, res_grpc.session_id, res_grpc.quota_window), ("quota", "sess-grpc", "weekly"))
        self.assertIsNotNone(res_grpc.resume_after)

        # String "429" status code + quotaResetTimeStamp.
        out_str429 = json.dumps({
            "status": "ERROR",
            "error": {"code": "429", "quotaResetTimeStamp": "2026-12-23T00:00:00Z", "quota_window": "5h"},
        })
        res_str429 = agy_runner.parse_json(out_str429, exit_code=1)
        self.assertEqual(
            (res_str429.status, res_str429.resume_after, res_str429.quota_window),
            ("quota", "2026-12-23T00:00:00Z", "5h"),
        )

        # Plain-text message mentioning 429 / RESOURCE_EXHAUSTED still never classifies as quota.
        res_text = agy_runner.parse_json(
            json.dumps({"status": "error", "error": {"message": "429 RESOURCE_EXHAUSTED try later"}}),
            exit_code=1,
        )
        self.assertEqual((res_text.status, res_text.is_error), ("failed", True))

    def test_parse_quota_nan_infinity_huge_duration_and_non_integer_minutes_never_raise(self):
        # JSON with NaN/Infinity (Python json.loads accepts them by default), huge durations,
        # non-integer window_minutes (300.9), and non-str/int service code values.
        cases = [
            ('{"status": "RESOURCE_EXHAUSTED", "error": {"retry_after": NaN, "window_minutes": NaN}}', None, None),
            ('{"status": "RESOURCE_EXHAUSTED", "error": {"retry_after": Infinity, "window_minutes": Infinity}}', None, None),
            ('{"status": "RESOURCE_EXHAUSTED", "error": {"retry_after": -Infinity, "window_minutes": -Infinity}}', None, None),
            ('{"status": "RESOURCE_EXHAUSTED", "error": {"retry_after": "NaN", "reset_time": NaN}}', None, None),
            ('{"status": "RESOURCE_EXHAUSTED", "error": {"retry_after": "Infinity", "reset_time": Infinity}}', None, None),
            ('{"status": "RESOURCE_EXHAUSTED", "error": {"retry_after": "999999999h"}}', None, None),
            ('{"status": "RESOURCE_EXHAUSTED", "error": {"retry_after": 1e18}}', None, None),
            ('{"status": "RESOURCE_EXHAUSTED", "error": {"window_minutes": 300.9}}', None, None),
            ('{"status": "RESOURCE_EXHAUSTED", "error": {"window_minutes": 300.0}}', None, "5h"),
        ]
        for payload, exp_resume, exp_window in cases:
            with self.subTest(payload=payload):
                res = agy_runner.parse_json(payload, exit_code=1)
                self.assertEqual(res.status, "quota")
                self.assertEqual(res.resume_after, exp_resume)
                self.assertEqual(res.quota_window, exp_window)
        # Non-str/int values on error code keys never crash or misclassify _service_code().
        weird_err = json.dumps({"status": "ERROR", "error": {"code": {"nested": "UNAVAILABLE"}, "reason": ["UNAVAILABLE"]}})
        self.assertEqual(agy_runner.parse_json(weird_err, exit_code=1).error_code, "")

    def test_parse_failure_and_garbage(self):
        res = agy_runner.parse_json(json.dumps({"status": "ERROR", "error": "quota exceeded please"}), exit_code=1)
        self.assertEqual((res.status, res.is_error), ("failed", True))  # free text never maps to quota
        bad = agy_runner.parse_json("not json", exit_code=0)
        self.assertEqual((bad.status, bad.is_error), ("failed", True))


class AgyQuotaReaderTest(unittest.TestCase):
    def _fake(self, tmp: str, body: str) -> dict[str, str]:
        p = Path(tmp) / "agy"
        p.write_text("#!/bin/sh\n" + body)
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
        return {"PATH": tmp + os.pathsep + os.environ.get("PATH", ""), "LOOME_AGY_BIN": ""}

    def _reader(self):
        mod = _load("adapters/antigravity/quota/agy_usage.py", "loome_agy_usage")
        return mod.AgyUsageReader()

    def test_reads_gemini_group_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._fake(tmp, f"cat <<'EOF'\n{json.dumps(USAGE)}\nEOF\n")
            buckets = self._reader().read(env)
        self.assertEqual({b.pool for b in buckets}, {"agy-gemini"})
        self.assertEqual([b.window for b in buckets], ["weekly", "5h"])
        self.assertAlmostEqual(buckets[0].remaining_fraction, 0.635)
        self.assertEqual(buckets[0].reset_at, "2026-12-08T05:58:48Z")
        self.assertIsNone(buckets[1].reset_at)  # 1970 epoch means no active window

    def test_bin_override_and_errors_raise(self):
        mod = _load("adapters/antigravity/quota/agy_usage.py", "loome_agy_usage_err")
        with tempfile.TemporaryDirectory() as tmp:
            reader = mod.AgyUsageReader()
            with self.assertRaisesRegex(mod.AgyUsageError, "exited 3"):
                reader.read(self._fake(tmp, "exit 3\n"))
            with self.assertRaises(mod.AgyUsageError):
                reader.read(self._fake(tmp, "echo not-json\n"))
            with self.assertRaises(mod.AgyUsageError):
                reader.read({"LOOME_AGY_BIN": str(Path(tmp) / "missing")})

    def test_renamed_pools_read_under_their_own_id_and_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._fake(tmp, f"cat <<'EOF'\n{json.dumps(USAGE)}\nEOF\n")
            buckets = self._reader().read(env, pools={"agy-b": {"host": "antigravity", "group": "Gemini Models"}})
        self.assertEqual({b.pool for b in buckets}, {"agy-b"})
        self.assertTrue(buckets)

    def test_discover_contract(self):
        readers = discover_readers(REPO / "adapters")
        self.assertIn(("agy-gemini",), [tuple(r.pools) for r in readers])

    def test_strips_acp_env_vars_while_honoring_explicit_overrides(self):
        from unittest import mock

        stripped = (
            "AGY_CLI_FORCE_FILE_TOKEN_STORAGE",
            "AGY_ACP_FORCE_FILE_TOKEN_STORAGE",
            "ANTIGRAVITY_APP_DATA_DIR",
            "GEMINI_HOME",
            "GEMINI_DIR",
        )
        with tempfile.TemporaryDirectory() as tmp:
            dump = Path(tmp) / "env.json"
            agy_path = Path(tmp) / "agy"
            agy_path.write_text(
                f"#!{sys.executable}\n"
                "import json, os\n"
                f"keys = {list(stripped)!r}\n"
                f"open({str(dump)!r}, 'w').write(json.dumps({{k: os.environ.get(k) for k in keys}}))\n"
                f"print(json.dumps({USAGE!r}))\n",
                encoding="utf-8",
            )
            agy_path.chmod(agy_path.stat().st_mode | stat.S_IEXEC)
            base_env = {"PATH": tmp + os.pathsep + os.environ.get("PATH", ""), "LOOME_AGY_BIN": ""}
            polluted = {k: f"leaked-{k}" for k in stripped}
            with mock.patch.dict(os.environ, polluted):
                buckets = self._reader().read(base_env)
                self.assertTrue(buckets)
                seen = json.loads(dump.read_text(encoding="utf-8"))
                self.assertEqual(seen, {k: None for k in stripped})
                # Explicit caller override must win over inherited stripping.
                buckets2 = self._reader().read({**base_env, "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "explicit-val"})
                self.assertTrue(buckets2)
                seen2 = json.loads(dump.read_text(encoding="utf-8"))
                self.assertEqual(seen2["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"], "explicit-val")

    def test_nonzero_exit_includes_sanitized_stderr_or_stdout_snippet(self):
        mod = _load("adapters/antigravity/quota/agy_usage.py", "loome_agy_usage_diag")
        with tempfile.TemporaryDirectory() as tmp:
            reader = mod.AgyUsageReader()
            cases = [
                ("token=\"super secret with spaces\" ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
                 ["super secret", "ghp_ABCDEF"]),
                ("Authorization: Digest username=\"alice\", response=\"deadbeef1234\"",
                 ["deadbeef1234"]),
                ("Cookie: session=abc123; other=xyz789",
                 ["abc123", "xyz789"]),
                ("-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA123456\n-----END RSA PRIVATE KEY-----",
                 ["MIIEowIBAAKCAQEA123456"]),
                ("error reading /Users/realperson/file for alice@corp.com 13812345678",
                 ["/Users/realperson", "alice@corp.com", "13812345678"]),
            ]
            for idx, (payload, forbidden) in enumerate(cases, 1):
                with self.subTest(payload=payload):
                    agy_path = Path(tmp) / "agy"
                    agy_path.write_text(
                        f"#!{sys.executable}\nimport sys\nsys.stderr.write({payload!r} + '\\n')\nsys.exit(1)\n",
                        encoding="utf-8",
                    )
                    agy_path.chmod(agy_path.stat().st_mode | stat.S_IEXEC)
                    with self.assertRaises(mod.AgyUsageError) as cm:
                        reader.read({"PATH": tmp + os.pathsep + os.environ.get("PATH", ""), "LOOME_AGY_BIN": ""})
                    msg = str(cm.exception)
                    self.assertIn("agy usage exited 1:", msg)
                    self.assertNotIn("\n", msg)
                    for secret in forbidden:
                        self.assertNotIn(secret, msg)

            env_out = self._fake(tmp, "echo 'fallback stdout error Authorization: Bearer secret999'\nexit 2\n")
            with self.assertRaises(mod.AgyUsageError) as cm2:
                reader.read(env_out)
            msg2 = str(cm2.exception)
            self.assertIn("agy usage exited 2:", msg2)
            self.assertIn("fallback stdout error", msg2)
            self.assertNotIn("secret999", msg2)

    def test_runner_declares_scrub_env_for_acp_vars(self):
        expected = {
            "AGY_CLI_FORCE_FILE_TOKEN_STORAGE",
            "AGY_ACP_FORCE_FILE_TOKEN_STORAGE",
            "ANTIGRAVITY_APP_DATA_DIR",
            "GEMINI_HOME",
            "GEMINI_DIR",
        }
        self.assertTrue(expected <= set(getattr(agy_runner.AgyRunner, "scrub_env", ())))

    def test_agy_usage_uses_closed_pipe_stdin_and_new_session(self):
        """Even when invoked with /dev/null on parent stdin, agy usage gets a closed FIFO and new session."""
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "usage_stdin_probe.json"
            agy_path = Path(tmp) / "agy"
            agy_path.write_text(
                f"#!{sys.executable}\n"
                "import json, os, stat, sys\n"
                "st = os.fstat(0).st_mode\n"
                "info = {\n"
                "    'is_fifo': stat.S_ISFIFO(st),\n"
                "    'is_chr': stat.S_ISCHR(st),\n"
                "    'eof_data': sys.stdin.read(),\n"
                "    'new_session': (os.getsid(0) == os.getpid()) if hasattr(os, 'getsid') else True,\n"
                "}\n"
                f"open({str(probe)!r}, 'w', encoding='utf-8').write(json.dumps(info))\n"
                f"print(json.dumps({USAGE!r}))\n",
                encoding="utf-8",
            )
            agy_path.chmod(agy_path.stat().st_mode | stat.S_IEXEC)
            driver = (
                "import sys\n"
                f"sys.path.insert(0, {str(REPO)!r})\n"
                "from adapters.antigravity.quota.agy_usage import AgyUsageReader\n"
                f"buckets = AgyUsageReader().read({{'LOOME_AGY_BIN': {str(agy_path)!r}}})\n"
                "assert len(buckets) == 2, buckets\n"
            )
            proc = subprocess.run(
                [sys.executable, "-B", "-c", driver],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            info = json.loads(probe.read_text(encoding="utf-8"))
            self.assertTrue(info["is_fifo"], info)
            self.assertFalse(info["is_chr"], info)
            self.assertEqual(info["eof_data"], "")
            self.assertTrue(info["new_session"], info)


if __name__ == "__main__":
    unittest.main()
