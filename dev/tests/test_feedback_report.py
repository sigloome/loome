"""Tests for Step 8: `delivery.py feedback draft|send`, destination resolution, skill-declared fields, PV-5."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_testing import TestsTestCase, write_json  # noqa: E402


class FeedbackReportTests(TestsTestCase):
    def setUp(self):
        super().setUp()
        self.state_root = self.tmp / "state-root"
        self.state_root.mkdir()
        self.env["LOOME_STATE_ROOT"] = str(self.state_root)
        self.fake_bin = self.tmp / "fake-bin"
        self.fake_bin.mkdir()
        self.env["PATH"] = f"{self.fake_bin}:{self.env.get('PATH', '')}"

    def set_pipeline(self, pipe: dict) -> None:
        path = self.repo / ".loome" / "config" / "project.json"
        conf = json.loads(path.read_text(encoding="utf-8"))
        conf["delivery"]["pipeline"] = pipe
        write_json(path, conf)

    def _install_mock_cli(self, name: str, log_file: Path, url_out: str, *, stderr_out: str = "") -> None:
        script = self.fake_bin / name
        script.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "if sys.argv[1:2] == ['auth']:\n"
            f"    bad = os.path.exists({str(self.fake_bin / (name + '.noauth'))!r})\n"
            f"    bad_inactive = os.path.exists({str(self.fake_bin / (name + '.noauth-inactive'))!r}) and '--active' not in sys.argv\n"
            "    sys.exit(1 if bad or bad_inactive else 0)\n"
            f"with open({str(log_file)!r}, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            f"if {stderr_out!r}:\n"
            f"    sys.stderr.write({stderr_out!r} + '\\n')\n"
            f"print({url_out!r})\n",
            encoding="utf-8",
        )
        script.chmod(stat.S_IRWXU)

    def _seed_group(self, kind: str, detail: str, *, repo: str = "loome") -> str:
        ev_file = self.tmp / f"ev-{kind}-{repo}.jsonl"
        events = [
            {"at": "2026-11-30T10:00:00Z", "host": "claude-code", "session": "s1",
             "repo": repo, "kind": kind, "features": {"tool": "bash", "error_class": "perm"},
             "subject_version": "abc1111", "detail": detail},
            {"at": "2026-11-30T11:00:00Z", "host": "codex", "session": "s2",
             "repo": repo, "kind": kind, "features": {"tool": "bash", "error_class": "perm"},
             "subject_version": "def2222", "detail": detail},
            {"at": "2026-11-30T12:00:00Z", "host": "codex", "session": "s3",
             "repo": repo, "kind": kind, "features": {"tool": "bash", "error_class": "perm"},
             "subject_version": "def2222", "detail": detail},
        ]
        ev_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
        self.ok("signals", "import", "--from", str(ev_file))
        grouped = self.ok("signals", "group", "--write")
        return next(
            g["fingerprint"] for g in grouped["groups"]
            if g["kind"] == kind and (not repo or repo in (g.get("repos") or []))
        )

    def test_draft_skill_fields_redaction_and_business_rejection(self):
        # Register a user skill declaring feedback fields in ~/.loome/user/skills/ext-feedback/SKILL.md.
        skill_dir = self.home / ".loome" / "user" / "skills" / "ext-feedback"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: ext-feedback\ndescription: test\nfeedback-fields:\n  - ext_env\n---\n\n"
            "## Feedback fields\n\n"
            "| Field | Description |\n| --- | --- |\n"
            "| `project` | Project slug |\n"
            "| `team_channel` | Channel name |\n",
            encoding="utf-8",
        )

        # Fake loome source checkout using real local/install-source.json + dict install-ledger.json.
        fake_src = self.tmp / "fake-loome-src"
        fake_src.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=fake_src, env=self.env, check=True)
        subprocess.run(["git", "remote", "add", "origin", "git@github.com:org/loome.git"],
                       cwd=fake_src, env=self.env, check=True)
        subprocess.run(["git", "remote", "set-url", "--add", "--push", "origin",
                        "ssh://git@gitlab.example.com:2222/team/loome.git"],
                       cwd=fake_src, env=self.env, check=True)
        write_json(self.home / ".loome" / "local" / "install-source.json", {"path": str(fake_src)})
        write_json(self.home / ".loome" / "install-ledger.json", {
            "source": {"commit": "a1b2c3d4e5f60123456789abcdef0123456789ab", "dirty": False},
        })

        # External extension skill in ~/.loome/local/external/.../SKILL.md also contributes fields.
        ext_skill = self.home / ".loome" / "local" / "external" / "ext-pkg" / "skills" / "ext-one"
        ext_skill.mkdir(parents=True)
        (ext_skill / "SKILL.md").write_text(
            "---\nname: ext-one\ndescription: test\n---\n\n## Feedback fields\n\n- `ext_slot`: slot id\n",
            encoding="utf-8",
        )

        fp_harness = self._seed_group("permission", "loome delivery.py prompted for token ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
        fp_biz = self._seed_group("test_failure", "checkout tax calc mismatch", repo="app")

        # 1. report: off -> refused (PS-1).
        self.set_pipeline({"preset": "minimal@1"})
        self.fails("feedback", "draft", fp_harness, code=1, error="state")

        # 2. standard@1 (report: suggest, destination: origin): business group refused; harness group drafted.
        self.set_pipeline({"preset": "standard@1"})
        self.fails("feedback", "draft", fp_biz, code=1, error="invalid")

        draft = self.ok(
            "feedback", "draft", fp_harness,
            "--field", "ext_env=staging",
            "--field", f"team_channel=contact alice@example.com at {self.home}/secret",
        )
        self.assertEqual(draft["draft_kind"], "issue")
        self.assertEqual(draft["destination"]["provider"], "github")
        self.assertEqual(draft["destination"]["repo"], "org/loome")
        self.assertIn("https://gitlab.example.com/team/loome", draft["destination"]["alternatives"])
        self.assertEqual(draft["skill_fields"]["ext_env"], "staging")
        self.assertEqual(draft["skill_fields"]["project"], "demo")
        self.assertEqual(draft["skill_fields"]["ext_slot"], "<fill before sending>")
        # Secrets, emails, and home paths are redacted in the draft (PV-2), and install-ledger commit is used.
        md = Path(draft["draft_path"]).read_text(encoding="utf-8")
        self.assertIn("a1b2c3d4e5f6", md)
        self.assertNotIn("ghp_ABCDEF", md)
        self.assertNotIn("alice@example.com", md)
        self.assertNotIn(str(self.home), md)
        self.assertEqual(Path(draft["draft_path"]).stat().st_mode & 0o777, 0o600)
        # Sending a draft with an unfilled placeholder is refused.
        self.fails("feedback", "send", fp_harness, "--confirm", code=1, error="invalid")

    def test_send_requires_confirm_files_github_and_comments_on_recurrence(self):
        self.set_pipeline({
            "preset": "standard@1",
            "stages": {"report": {"mode": "suggest", "destination": "github:org/loome"}},
        })
        fp = self._seed_group("permission", "loome hook prompt on delivery.py")
        # Never-drafted fingerprint cannot be sent.
        self.fails("feedback", "send", fp, "--confirm", code=1, error="not_found")

        draft = self.ok("feedback", "draft", fp)

        # PV-5: sending without --confirm is ALWAYS refused.
        self.fails("feedback", "send", fp, code=1, error="confirmation_required")

        # --draft outside drafts/ is refused.
        outside = self.tmp / "outside.md"
        outside.write_text("# forged\n", encoding="utf-8")
        self.fails("feedback", "send", fp, "--confirm", "--draft", str(outside), code=1, error="invalid")

        # Hand-editing draft without passing updated --draft-sha256 is refused (TOCTOU guard).
        dpath = Path(draft["draft_path"])
        orig_md = dpath.read_text(encoding="utf-8")
        long_sha_note = "\n" + ("word " * 55) + "commit 0123456789abcdef0123456789abcdef01234567\n"
        edited_md = orig_md + long_sha_note
        dpath.write_text(edited_md, encoding="utf-8")
        self.fails("feedback", "send", fp, "--confirm", code=1, error="invalid")

        # Defense-in-depth PV-2: hand-editing an unredacted email into draft blocks send even with matching sha256.
        leak_md = orig_md + "\nleak: bob@example.com\n"
        dpath.write_text(leak_md, encoding="utf-8")
        leak_sha = hashlib.sha256(leak_md.encode("utf-8")).hexdigest()
        self.fails("feedback", "send", fp, "--confirm", "--draft-sha256", leak_sha, code=1, error="invalid")

        # Valid >200-char line + 40-char git SHA succeeds when reviewed --draft-sha256 is supplied;
        # stderr upgrade URL does not hijack the stdout issue URL.
        dpath.write_text(edited_md, encoding="utf-8")
        edited_sha = hashlib.sha256(edited_md.encode("utf-8")).hexdigest()
        gh_log = self.tmp / "gh.log"
        self._install_mock_cli(
            "gh", gh_log, "https://github.com/org/loome/issues/42",
            stderr_out="A new release of gh is available: https://github.com/cli/cli/releases/tag/v9.9.9",
        )
        sent = self.ok("feedback", "send", fp, "--confirm", "--draft-sha256", edited_sha)
        self.assertEqual(sent["action"], "create")
        self.assertEqual(sent["issue_url"], "https://github.com/org/loome/issues/42")
        logged = [json.loads(ln) for ln in gh_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(logged[0][:3], ["issue", "create", "--repo=org/loome"])

        # Re-sending the already-sent draft SHA is refused.
        self.fails("feedback", "send", fp, "--confirm", "--draft-sha256", edited_sha, code=1, error="state")

        groups_doc = json.loads((self.state_root / "feedback" / "groups.json").read_text(encoding="utf-8"))
        matched_g = next(g for g in groups_doc["groups"] if g["fingerprint"] == fp)
        self.assertEqual(matched_g["issue_url"], "https://github.com/org/loome/issues/42")

        # Next occurrence -> draft becomes a comment draft, send calls `gh issue comment`.
        draft2 = self.ok("feedback", "draft", fp)
        self.assertEqual(draft2["draft_kind"], "comment")
        self.assertEqual(draft2["issue_url"], "https://github.com/org/loome/issues/42")
        sent2 = self.ok("feedback", "send", fp, "--confirm")
        self.assertEqual(sent2["action"], "comment")
        logged = [json.loads(ln) for ln in gh_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(logged[1][:2], ["issue", "comment"])
        self.assertEqual(logged[1][-2:], ["--", "https://github.com/org/loome/issues/42"])

    def test_extension_gitlab_destination_and_local_destination(self):
        # User extension in ~/.loome/user/extensions.json routed to its GitLab source.
        write_json(self.home / ".loome" / "user" / "extensions.json", {
            "extensions": {
                "my-ext": {"source": {"git": "https://user:secret@gitlab.example.com/group/my-ext.git"}}
            }
        })
        self.set_pipeline({"preset": "standard@1"})
        fp = self._seed_group("tool_error", "my-ext skill failed", repo="my-ext")

        draft = self.ok("feedback", "draft", fp, "--extension", "my-ext")
        self.assertEqual(draft["destination"]["mode"], "extension")
        self.assertEqual(draft["destination"]["provider"], "gitlab")
        self.assertEqual(draft["destination"]["repo"], "gitlab.example.com/group/my-ext")
        self.assertNotIn("secret", draft["destination"]["url"])

        glab_log = self.tmp / "glab.log"
        self._install_mock_cli("glab", glab_log, "https://gitlab.example.com/group/my-ext/-/issues/7")
        sent = self.ok("feedback", "send", fp, "--confirm")
        self.assertEqual(sent["issue_url"], "https://gitlab.example.com/group/my-ext/-/issues/7")
        logged = [json.loads(ln) for ln in glab_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(logged[0][:3], ["issue", "create", "--repo=gitlab.example.com/group/my-ext"])

        # Follow-up comment on GitLab issue calls `glab issue note --repo=... -- 7`.
        self.ok("feedback", "draft", fp, "--extension", "my-ext")
        self.ok("feedback", "send", fp, "--confirm")
        logged = [json.loads(ln) for ln in glab_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(logged[1][:3], ["issue", "note", "--repo=gitlab.example.com/group/my-ext"])
        self.assertEqual(logged[1][-2:], ["--", "7"])

        # Switching destination to `local` AFTER drafting blocks send and suppresses report_candidates in reconcile.
        fp2 = self._seed_group("nudge", "loome continue nudge")
        self.set_pipeline({
            "preset": "standard@1",
            "stages": {"report": {"mode": "suggest", "destination": "github:org/loome"}},
        })
        self.ok("feedback", "draft", fp2)
        self.set_pipeline({
            "preset": "standard@1",
            "stages": {"report": {"mode": "suggest", "destination": "local"}},
        })
        self.fails("feedback", "send", fp2, "--confirm", code=1, error="state")
        rec = self.ok("feedback", "reconcile")
        self.assertEqual(rec["report_candidates"], [])

    def test_send_without_usable_cli_hands_over_to_gui_and_record_files_it(self):
        self.set_pipeline({
            "preset": "standard@1",
            "stages": {"report": {"mode": "suggest", "destination": "github:org/loome"}},
        })
        fp = self._seed_group("permission", "loome hook prompt on delivery.py")
        draft = self.ok("feedback", "draft", fp)
        body = Path(draft["draft_path"]).read_text(encoding="utf-8")

        # (a) CLI missing: no error, GitHub prefilled URL, nothing recorded as sent.
        self.env["PATH"] = f"{self.fake_bin}:/usr/bin:/bin"
        gui = self.ok("feedback", "send", fp, "--confirm")
        self.assertEqual(gui["action"], "gui")
        self.assertEqual(gui["reason"], "missing_cli")
        self.assertEqual(gui["body_path"], draft["draft_path"])
        self.assertEqual(gui["fingerprint"], fp)
        self.assertTrue(gui["new_issue_url"].startswith("https://github.com/org/loome/issues/new?title="))
        self.assertFalse(gui["body_too_long"])
        q = parse_qs(urlsplit(gui["new_issue_url"]).query)
        self.assertEqual(q["title"], [gui["title"]])
        self.assertEqual(q["body"], [body])
        self.assertNotIn("last_sent_at", json.loads((self.state_root / "feedback" / "reports.json").read_text())[fp])

        # (b) CLI present but not authenticated.
        gh_log = self.tmp / "gh.log"
        self._install_mock_cli("gh", gh_log, "https://github.com/org/loome/issues/42")
        (self.fake_bin / "gh.noauth").write_text("", encoding="utf-8")
        self.env["PATH"] = f"{self.fake_bin}:/usr/bin:/bin"
        gui = self.ok("feedback", "send", fp, "--confirm")
        self.assertEqual((gui["action"], gui["reason"]), ("gui", "not_authenticated"))
        self.assertFalse(gh_log.exists())

        # record: a URL of another repo or host is refused, even with --confirm.
        self.fails("feedback", "record", fp, "--issue-url", "https://github.com/other/repo/issues/1", code=1, error="confirmation_required")
        self.fails("feedback", "record", fp, "--confirm", "--issue-url", "https://github.com/other/repo/issues/1", code=1, error="invalid")
        self.fails("feedback", "record", fp, "--confirm", "--issue-url", "https://evil.example.com/org/loome/issues/1", code=1, error="invalid")
        # (c) matching URL records what a CLI send records.
        rec = self.ok("feedback", "record", fp, "--confirm", "--issue-url", "https://github.com/org/loome/issues/9")
        self.assertEqual(rec["issue_url"], "https://github.com/org/loome/issues/9")
        entry = json.loads((self.state_root / "feedback" / "reports.json").read_text())[fp]
        body_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
        self.assertEqual(entry["issue_url"], "https://github.com/org/loome/issues/9")
        self.assertEqual(entry["last_sent_sha256"], body_sha)
        self.assertEqual(entry["sent_shas"], [body_sha])
        self.assertEqual(entry["last_sent_count"], entry["group_count_at_draft"])
        self.assertEqual(entry["last_sent_last_seen"], entry["group_last_seen_at_draft"])
        self.assertIn("last_sent_at", entry)
        self.fails("feedback", "record", fp, "--confirm", "--issue-url", "https://github.com/org/loome/issues/9", code=1, error="state")

        # Recurrence: the comment draft hands over the existing issue URL for the agent to paste into.
        self.ok("feedback", "draft", fp)
        gui = self.ok("feedback", "send", fp, "--confirm")
        self.assertEqual(gui["action"], "gui")
        self.assertEqual(gui["comment_on_url"], "https://github.com/org/loome/issues/9")
        self.assertNotIn("new_issue_url", gui)
        rec = self.ok("feedback", "record", fp, "--confirm", "--comment-url", "https://github.com/org/loome/issues/9#issuecomment-5")
        self.assertEqual(rec["action"], "comment")
        entry = json.loads((self.state_root / "feedback" / "reports.json").read_text())[fp]
        self.assertEqual(len(entry["comments"]), 1)

    def test_gui_handoff_gitlab_url_and_long_body(self):
        write_json(self.home / ".loome" / "user" / "extensions.json", {
            "extensions": {"my-ext": {"source": {"git": "https://gitlab.example.com/group/my-ext.git"}}}
        })
        self.set_pipeline({"preset": "standard@1"})
        fp = self._seed_group("tool_error", "my-ext skill failed", repo="my-ext")
        draft = self.ok("feedback", "draft", fp, "--extension", "my-ext")
        self.env["PATH"] = f"{self.fake_bin}:/usr/bin:/bin"
        gui = self.ok("feedback", "send", fp, "--confirm")
        self.assertEqual(gui["action"], "gui")
        self.assertTrue(gui["new_issue_url"].startswith("https://gitlab.example.com/group/my-ext/-/issues/new?"))
        q = parse_qs(urlsplit(gui["new_issue_url"]).query)
        self.assertEqual(q["issue[title]"], [gui["title"]])
        self.assertEqual(q["issue[description]"], [Path(draft["draft_path"]).read_text(encoding="utf-8")])

        # A body that makes the URL too long is left out; only the title is prefilled.
        dpath = Path(draft["draft_path"])
        long_md = dpath.read_text(encoding="utf-8") + ("filler line of text\n" * 600)
        dpath.write_text(long_md, encoding="utf-8")
        sha = hashlib.sha256(long_md.encode("utf-8")).hexdigest()
        gui = self.ok("feedback", "send", fp, "--confirm", "--draft-sha256", sha)
        self.assertTrue(gui["body_too_long"])
        self.assertLess(len(gui["new_issue_url"]), 1000)
        self.assertNotIn("description", gui["new_issue_url"])

        # GitLab record: matching project passes.
        self.fails("feedback", "record", fp, "--confirm", "--issue-url", "https://gitlab.example.com/group/other/-/issues/3", code=1, error="invalid")
        rec = self.ok("feedback", "record", fp, "--confirm", "--issue-url", "https://gitlab.example.com/group/my-ext/-/issues/3")
        self.assertEqual(rec["issue_url"], "https://gitlab.example.com/group/my-ext/-/issues/3")

    def _gui_ready(self, destination="github:org/loome", **draft_kw):
        self.set_pipeline({
            "preset": "standard@1",
            "stages": {"report": {"mode": "suggest", "destination": destination}},
        })
        fp = self._seed_group("permission", "loome hook prompt on delivery.py")
        draft = self.ok("feedback", "draft", fp)
        self.env["PATH"] = f"{self.fake_bin}:/usr/bin:/bin"
        return fp, draft

    def test_record_is_bound_to_the_draft_that_send_handed_over(self):
        fp, draft = self._gui_ready()
        url = "https://github.com/org/loome/issues/9"
        # (A) record without a prior send (gui hand-over) is refused; nothing is marked sent.
        self.fails("feedback", "record", fp, "--confirm", "--issue-url", url, code=1, error="state")
        reports = self.state_root / "feedback" / "reports.json"
        self.assertNotIn("last_sent_at", json.loads(reports.read_text())[fp])
        # (B) the draft changed after the hand-over: refused.
        self.ok("feedback", "send", fp, "--confirm")
        self.assertIn("gui_pending_sha256", json.loads(reports.read_text())[fp])
        dpath = Path(draft["draft_path"])
        dpath.write_text(dpath.read_text(encoding="utf-8") + "\nextra line\n", encoding="utf-8")
        self.fails("feedback", "record", fp, "--confirm", "--issue-url", url, code=1, error="state")
        # Restoring the handed-over content records it and clears the pending marker.
        dpath.write_text(dpath.read_text(encoding="utf-8").replace("\nextra line\n", ""), encoding="utf-8")
        self.ok("feedback", "record", fp, "--confirm", "--issue-url", url.replace("org/loome", "ORG/Loome"))
        self.assertNotIn("gui_pending_sha256", json.loads(reports.read_text())[fp])

    def test_record_report_stage_off_and_comment_number_and_gitlab_path(self):
        fp, draft = self._gui_ready()
        self.ok("feedback", "send", fp, "--confirm")
        # GitHub never accepts the GitLab `/-/issues/N` form.
        self.fails("feedback", "record", fp, "--confirm", "--issue-url", "https://github.com/org/loome/-/issues/9", code=1, error="invalid")
        self.ok("feedback", "record", fp, "--confirm", "--issue-url", "https://github.com/org/loome/issues/9")
        self.ok("feedback", "draft", fp)
        self.ok("feedback", "send", fp, "--confirm")
        # The comment must be on the recorded issue.
        self.fails("feedback", "record", fp, "--confirm", "--comment-url", "https://github.com/org/loome/issues/10#issuecomment-1", code=1, error="invalid")
        self.set_pipeline({"preset": "minimal@1"})
        self.fails("feedback", "record", fp, "--confirm", "--comment-url", "https://github.com/org/loome/issues/9#issuecomment-1", code=1, error="state")

    def test_gui_url_keeps_scheme_and_port_and_record_compares_them(self):
        write_json(self.home / ".loome" / "user" / "extensions.json", {
            "extensions": {"my-ext": {"source": {"git": "http://gitlab.example.com:8080/group/my-ext.git"}}}
        })
        self.set_pipeline({"preset": "standard@1"})
        fp = self._seed_group("tool_error", "my-ext skill failed", repo="my-ext")
        self.ok("feedback", "draft", fp, "--extension", "my-ext")
        self.env["PATH"] = f"{self.fake_bin}:/usr/bin:/bin"
        gui = self.ok("feedback", "send", fp, "--confirm")
        self.assertTrue(gui["new_issue_url"].startswith("http://gitlab.example.com:8080/group/my-ext/-/issues/new?"))
        self.fails("feedback", "record", fp, "--confirm", "--issue-url", "https://gitlab.example.com/group/my-ext/-/issues/3", code=1, error="invalid")
        self.fails("feedback", "record", fp, "--confirm", "--issue-url", "http://gitlab.example.com:9090/group/my-ext/-/issues/3", code=1, error="invalid")
        self.ok("feedback", "record", fp, "--confirm", "--issue-url", "http://gitlab.example.com:8080/Group/my-ext/-/issues/3")

    def test_gh_inactive_account_failure_does_not_force_gui(self):
        fp, _ = self._gui_ready()
        gh_log = self.tmp / "gh.log"
        self._install_mock_cli("gh", gh_log, "https://github.com/org/loome/issues/42")
        (self.fake_bin / "gh.noauth-inactive").write_text("", encoding="utf-8")
        sent = self.ok("feedback", "send", fp, "--confirm")
        self.assertEqual(sent["action"], "create")
        self.assertEqual(sent["issue_url"], "https://github.com/org/loome/issues/42")


if __name__ == "__main__":
    unittest.main()
