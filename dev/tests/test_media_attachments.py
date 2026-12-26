"""[WI-99c2b36e] Tests for media attachment storage, extraction, GitLab fetching, CLI, autopilot & runners."""

from __future__ import annotations

import datetime as dt
import http.server
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
WORKFLOW_DIR = REPO / "core" / "delivery-workflow"
DELIVERY = WORKFLOW_DIR / "delivery.py"
DATA_CLI = REPO / "core" / "store" / "loome_data.py"

for _p in (str(REPO), str(WORKFLOW_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import autopilot  # noqa: E402
import data as data_mod  # noqa: E402
import delivery as delivery_mod  # noqa: E402
import media as media_mod  # noqa: E402
import quota_runs  # noqa: E402
import work_items as work_items_mod  # noqa: E402
from core.runner.port import RunnerRequest, UnsupportedRequest  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402
from dev.tests.test_gitlab_intake_adapter import load_gitlab_collect  # noqa: E402

PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"
JPG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
WEBP_BYTES = b"RIFF\x18\x00\x00\x00WEBPVP8 \x0c\x00\x00\x000\x01\x00\x9d\x01\x2a\x01\x00\x01\x00\x00\x00"
GIF_BYTES = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
BMP_BYTES = b"BM\x1e\x00\x00\x00\x00\x00\x00\x00\x1a\x00\x00\x00\x0c\x00\x00\x00\x01\x00\x01\x00\x01\x00\x18\x00\x00\x00\xff\x00"
MP4_BYTES = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2mp41\x00\x00\x00\x08mdat"
MOV_BYTES = b"\x00\x00\x00\x14ftypqt  \x20\x05\x03\x00qt  \x00\x00\x00\x08moov"
WEBM_BYTES = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\x82\x84webm"
AVI_BYTES = b"RIFF\x20\x00\x00\x00AVI LIST\x00\x00\x00\x00"


def _load(rel: str, name: str):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


agy_runner = _load("adapters/antigravity/runner/agy_runner.py", "loome_test_media_agy_runner")
claude_runner = _load("adapters/claude-code/runner/claude_runner.py", "loome_test_media_claude_runner")
codex_runner = _load("adapters/codex/runner/codex_runner.py", "loome_test_media_codex_runner")
gitlab_media = _load("adapters/gitlab/intake/media.py", "loome_test_media_gitlab_media")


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


class MediaModuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-media-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        self.env_patch = mock.patch.dict(os.environ, {"HOME": str(self.home), "LOOME_STATE_ROOT": str(self.sr)})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def test_sniffing_and_validation_rejects_bad_magic_oversize_and_symlinks(self) -> None:
        """[WI-99c2b36e.AC1] Sniffing rejects bad magic, non-video ftyp brands, oversize files, and symlinks."""
        self.assertEqual(media_mod.sniff_image_bytes(PNG_BYTES), "image/png")
        self.assertEqual(media_mod.sniff_image_bytes(JPG_BYTES), "image/jpeg")
        self.assertEqual(media_mod.sniff_image_bytes(WEBP_BYTES), "image/webp")
        self.assertEqual(media_mod.sniff_image_bytes(GIF_BYTES), "image/gif")
        self.assertEqual(media_mod.sniff_image_bytes(BMP_BYTES), "image/bmp")
        self.assertIsNone(media_mod.sniff_image_bytes(b"<html>not png</html>"))

        self.assertEqual(media_mod.sniff_video_bytes(MP4_BYTES), "video/mp4")
        self.assertEqual(media_mod.sniff_video_bytes(MOV_BYTES), "video/quicktime")
        self.assertEqual(media_mod.sniff_video_bytes(WEBM_BYTES), "video/webm")
        self.assertEqual(media_mod.sniff_video_bytes(AVI_BYTES), "video/x-msvideo")
        self.assertIsNone(media_mod.sniff_video_bytes(b"plain text"))

        # Non-video ftyp brands & bogus moov/box sizes must be rejected.
        for bad_brand in (b"M4A ", b"heic", b"avif", b"mif1"):
            self.assertIsNone(media_mod.sniff_video_bytes(b"\x00\x00\x00\x14ftyp" + bad_brand + b"\x00" * 8))
        self.assertIsNone(media_mod.sniff_video_bytes(b"textmoov12345678"))
        self.assertIsNone(media_mod.sniff_video_bytes(b"\x00\x00\x00\x04moov1234"))

        with self.assertRaises(media_mod.MediaError):
            media_mod.validate_media_bytes(b"not an image", ".png")
        with self.assertRaises(media_mod.MediaError):
            media_mod.validate_media_bytes(b"not a video", ".mp4")
        with self.assertRaises(media_mod.MediaError):
            media_mod.validate_media_bytes(PNG_BYTES, ".svg")

        # Symlink file and traversal item_ref must be rejected.
        real = self.tmp / "real.png"
        real.write_bytes(PNG_BYTES)
        sym = self.tmp / "sym.png"
        sym.symlink_to(real)
        with self.assertRaises(media_mod.MediaError):
            media_mod.ingest_local_attachments(self.sr, "WI-1", [sym])
        with self.assertRaises(media_mod.MediaError):
            media_mod.safe_item_ref("..")

        # Oversize rejection.
        big_img = self.tmp / "huge.png"
        big_img.write_bytes(PNG_BYTES + (b"\x00" * media_mod.MAX_IMAGE_BYTES))
        with self.assertRaises(media_mod.MediaError):
            media_mod.ingest_local_attachments(self.sr, "WI-1", [big_img])

    def test_local_ingestion_permissions_collision_dedup_and_optional_preview(self) -> None:
        """[WI-99c2b36e.AC1] Local ingestion enforces permissions, collision safety, dedup, and ffmpeg hardening."""
        d1 = self.tmp / "a"
        d2 = self.tmp / "b"
        d1.mkdir()
        d2.mkdir()
        p1 = d1 / "shot.png"
        p2 = d2 / "shot.png"
        p1.write_bytes(PNG_BYTES)
        p2.write_bytes(PNG_BYTES + b"\x01\x02")
        vid = d1 / "clip.mp4"
        vid.write_bytes(MP4_BYTES)

        # Without ffmpeg: video ingestion still succeeds with no preview_path.
        with mock.patch.object(media_mod.shutil, "which", return_value=None):
            atts = media_mod.ingest_local_attachments(self.sr, "WI-abc", [p1, p2, p1, vid], origin="local")
        self.assertEqual(len(atts), 3)
        self.assertEqual(atts[0]["name"], "shot.png")
        self.assertTrue(atts[1]["name"].startswith("shot-") and atts[1]["name"].endswith(".png"))
        self.assertEqual(atts[2]["kind"], "video")
        self.assertNotIn("preview_path", atts[2])

        att_dir = media_mod.attachments_dir_for(self.sr, "WI-abc")
        self.assertEqual(stat.S_IMODE(att_dir.stat().st_mode), 0o700)
        for a in atts:
            lp = Path(a["local_path"])
            self.assertTrue(lp.is_file())
            self.assertEqual(stat.S_IMODE(lp.stat().st_mode), 0o600)

        # With mocked ffmpeg: storyboard preview <filename>.frames.jpg + hardening flags verified.
        seen_cmds: list[tuple[list[str], Any]] = []

        def fake_run(cmd, **kwargs):
            seen_cmds.append((list(cmd), kwargs.get("stdin")))
            if os.path.basename(cmd[0]) == "ffmpeg":
                Path(cmd[-1]).write_bytes(JPG_BYTES)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 0, "4.5\n", "")

        with mock.patch.object(media_mod.shutil, "which", side_effect=lambda b: f"/usr/bin/{b}"), \
             mock.patch.object(media_mod.subprocess, "run", side_effect=fake_run):
            vid_atts = media_mod.ingest_local_attachments(self.sr, "WI-vid", [vid], origin="bot:run:1")
        self.assertEqual(len(vid_atts), 1)
        prev = Path(vid_atts[0]["preview_path"])
        self.assertEqual(prev.name, "clip.mp4.frames.jpg")
        self.assertTrue(prev.is_file())
        # ffprobe and ffmpeg harden protocol whitelist & stdin.
        ffprobe_cmd, ffprobe_stdin = seen_cmds[0]
        ffmpeg_cmd, ffmpeg_stdin = seen_cmds[1]
        self.assertEqual(ffprobe_stdin, subprocess.DEVNULL)
        self.assertEqual(ffmpeg_stdin, subprocess.DEVNULL)
        self.assertIn("-protocol_whitelist", ffprobe_cmd)
        self.assertEqual(ffprobe_cmd[ffprobe_cmd.index("-protocol_whitelist") + 1], "file")
        self.assertIn("-nostdin", ffmpeg_cmd)
        self.assertIn("-protocol_whitelist", ffmpeg_cmd)
        self.assertEqual(ffmpeg_cmd[ffmpeg_cmd.index("-protocol_whitelist") + 1], "file")
        self.assertLess(ffmpeg_cmd.index("-protocol_whitelist"), ffmpeg_cmd.index("-i"))

    def test_extract_markdown_and_html_media(self) -> None:
        """[WI-99c2b36e.AC1] Extract image and video media from Markdown and HTML."""
        text = """
        Here is a screenshot:
        ![err](/uploads/sec111/screen.png)
        And a video link:
        [recording](/uploads/sec222/demo.mp4)
        And a project-prefixed upload:
        ![alt2](/-/project/42/uploads/sec333/photo.jpg)
        And HTML tags:
        <img src="https://gitlab.example.com/group/proj/uploads/sec444/banner.webp" />
        <video controls><source src="/group/proj/uploads/sec555/repro.mov" type="video/quicktime"></video>
        And a non-media doc link that must be ignored:
        [spec](https://gitlab.example.com/group/proj/-/issues/99)
        [archive](/uploads/sec666/logs.zip)
        """
        found = gitlab_media.extract_gitlab_media(
            text,
            web_url="https://gitlab.example.com/group/proj/-/issues/12",
            project_path="group/proj",
            origin="gitlab:description",
        )
        names = [f["name"] for f in found]
        self.assertEqual(names, ["screen.png", "demo.mp4", "photo.jpg", "banner.webp", "repro.mov"])
        self.assertEqual(
            found[0]["source_url"],
            "https://gitlab.example.com/group/proj/uploads/sec111/screen.png",
        )
        self.assertEqual(found[1]["kind"], "video")
        self.assertEqual(found[1]["secret"], "sec222")
        self.assertEqual(found[3]["kind"], "image")
        self.assertEqual(found[4]["kind"], "video")

    def test_fetch_gitlab_issue_media_downloads_and_blocks_cross_host_redirect(self) -> None:
        """[WI-99c2b36e.AC1] Fetch GitLab issue media safely while blocking cross-host token leaks and uncontained paths."""
        issue_payload = {
            "id": 10,
            "iid": 55,
            "web_url": "https://gitlab.example.com/group/proj/-/issues/55",
            "description": "See ![img1](/uploads/s1/a.png)\n" + ("x" * 700),
        }
        notes_payload = [
            {"id": 1, "system": True, "body": "assigned to @alice ![sys](/uploads/s0/sys.png)"},
            {"id": 2, "system": False, "body": "Repro clip: [vid](/uploads/s2/clip.mp4)"},
        ]

        def fake_api_runner(cmd, **kwargs):
            ep = cmd[2]
            if ep == "projects/group%2Fproj/issues/55":
                return subprocess.CompletedProcess(cmd, 0, json.dumps(issue_payload), "")
            if ep.startswith("projects/group%2Fproj/issues/55/notes"):
                return subprocess.CompletedProcess(cmd, 0, json.dumps(notes_payload), "")
            return subprocess.CompletedProcess(cmd, 1, "", "not found")

        seen_headers: list[tuple[str, str | None]] = []

        class FakeResp:
            def __init__(self, data: bytes, url: str) -> None:
                self._bio = io.BytesIO(data)
                self._url = url

            def read(self, n: int = -1) -> bytes:
                return self._bio.read(n)

            def geturl(self) -> str:
                return self._url

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_opener(req, timeout=30):
            seen_headers.append((req.full_url, req.get_header("Private-token")))
            if req.full_url.endswith("/uploads/s1/a.png"):
                return FakeResp(PNG_BYTES, req.full_url)
            if req.full_url.endswith("/uploads/s2/clip.mp4"):
                return FakeResp(MP4_BYTES, req.full_url)
            raise AssertionError(f"unexpected url: {req.full_url}")

        with mock.patch.dict(os.environ, {
            "GITLAB_URL": "https://gitlab.example.com",
            "GITLAB_TOKEN": "super-secret-tok",
        }, clear=True):
            atts, warnings = gitlab_media.fetch_issue_media(
                self.sr,
                "WI-55",
                ["https://gitlab.example.com/group/proj/-/issues/55"],
                api_runner=fake_api_runner,
                http_opener=fake_opener,
            )

        self.assertEqual(warnings, [])
        self.assertEqual([a["name"] for a in atts], ["a.png", "clip.mp4"])
        self.assertEqual(atts[0]["origin"], "gitlab:description")
        self.assertEqual(atts[1]["origin"], "gitlab:note:2")
        self.assertTrue(Path(atts[0]["local_path"]).is_file())
        self.assertTrue(Path(atts[1]["local_path"]).is_file())
        self.assertEqual(seen_headers[0][1], "super-secret-tok")

        # Cross-host redirect must be refused and token must NEVER appear in warnings.
        def redirect_opener(req, timeout=30):
            return FakeResp(PNG_BYTES, "https://evil.example.net/steal")

        with mock.patch.dict(os.environ, {
            "GITLAB_URL": "https://gitlab.example.com",
            "GITLAB_TOKEN": "super-secret-tok",
        }, clear=True):
            atts2, warnings2 = gitlab_media.fetch_issue_media(
                self.sr,
                "WI-56",
                ["https://gitlab.example.com/group/proj/-/issues/55"],
                api_runner=fake_api_runner,
                http_opener=redirect_opener,
            )
        self.assertTrue(warnings2)
        self.assertFalse(any("super-secret-tok" in w for w in warnings2))
        self.assertFalse(any("local_path" in a for a in atts2))

        # When no GitLab host is configured, env token must NEVER leak PRIVATE-TOKEN
        # or download third-party / unconfigured loopback URLs.
        leaked_calls: list[tuple[str, str | None]] = []

        def spy_opener(req, timeout=30):
            leaked_calls.append((req.full_url, req.get_header("Private-token")))
            return FakeResp(PNG_BYTES, req.full_url)

        with mock.patch.dict(os.environ, {
            "GITLAB_PERSONAL_ACCESS_TOKEN": "never-leak-tok",
        }, clear=True), mock.patch.object(gitlab_media, "_glab_host_token", return_value=None):
            atts3, warnings3 = gitlab_media.fetch_issue_media(
                self.sr,
                "WI-57",
                ["https://thirdparty.example.com/group/proj/-/issues/1"],
                existing=[
                    {"name": "ext.png", "kind": "image", "source_url": "https://evil.example.net/uploads/s/ext.png"},
                    {"name": "loop.png", "kind": "image", "source_url": "http://127.0.0.1:9999/uploads/s/loop.png"},
                ],
                api_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "{}", ""),
                http_opener=spy_opener,
            )
        self.assertEqual(leaked_calls, [])
        self.assertTrue(any("untrusted" in w or "unconfigured" in w for w in warnings3), warnings3)
        self.assertFalse(any("local_path" in a for a in atts3))

        # can_handle must NOT claim generic external /uploads/ URLs.
        with mock.patch.dict(os.environ, {"GITLAB_URL": "https://gitlab.example.com"}, clear=True):
            self.assertFalse(gitlab_media.can_handle({
                "source": "bot",
                "links": ["https://cdn.example.com/uploads/abc/shot.png"],
            }))
            self.assertFalse(gitlab_media.can_handle({
                "source": "bot",
                "links": ["https://github.com/org/repo/issues/1"],
            }))
            self.assertTrue(gitlab_media.can_handle({
                "source": "bot",
                "links": ["https://gitlab.example.com/group/proj/-/issues/1"],
            }))

        # Uncontained local_path/preview_path is stripped by materialize_for_item & fetch_issue_media.
        etc_passwd = "/etc/passwd"
        outside_file = self.tmp / "outside.png"
        outside_file.write_bytes(PNG_BYTES)
        stripped_mat, _ = media_mod.materialize_for_item(
            self.sr,
            "WI-58",
            {"source": "bot", "attachments": [
                {"name": "bad.png", "kind": "image", "local_path": etc_passwd, "preview_path": str(outside_file)},
            ]},
        )
        self.assertEqual(len(stripped_mat), 1)
        self.assertNotIn("local_path", stripped_mat[0])
        self.assertNotIn("preview_path", stripped_mat[0])
        stripped_gl, _ = gitlab_media.fetch_issue_media(
            self.sr,
            "WI-59",
            [],
            existing=[{"name": "bad.png", "kind": "image", "local_path": str(outside_file)}],
        )
        self.assertEqual(len(stripped_gl), 1)
        self.assertNotIn("local_path", stripped_gl[0])

        prompt_block = media_mod.format_media_prompt(atts, warnings=["test warn"])
        self.assertIn("a.png", prompt_block)
        self.assertIn("clip.mp4", prompt_block)
        self.assertIn("file-read tool", prompt_block)
        self.assertIn("test warn", prompt_block)

    def test_containment_blocks_external_symlink_parent_and_collision_symlink(self) -> None:
        """[WI-99c2b36e.AC1] Containment rejects external symlinked parents and symlinked collision targets."""
        item_dir = media_mod.attachments_dir_for(self.sr, "WI-symlink")
        item_dir.mkdir(parents=True, exist_ok=True)
        (item_dir / "shot.png").write_bytes(PNG_BYTES)
        evil_link = self.tmp / "evil-link"
        evil_link.symlink_to(item_dir)
        self.assertFalse(media_mod.is_contained_attachment_path(self.sr, "WI-symlink", str(evil_link / "shot.png")))
        self.assertTrue(media_mod.is_contained_attachment_path(self.sr, "WI-symlink", str(item_dir / "shot.png")))

        # Symlinked hash-suffixed collision target must be rejected cleanly (not chmodded).
        import hashlib
        first = media_mod.store_attachment_bytes(
            self.sr, "WI-symlink", "shot.png", PNG_BYTES, origin="local",
        )
        self.assertEqual(first["name"], "shot.png")
        alt_png = PNG_BYTES + b"1"
        alt_digest = hashlib.sha256(alt_png).hexdigest()
        target_collision = item_dir / f"shot-{alt_digest[:8]}.png"
        decoy = self.tmp / "decoy.png"
        decoy.write_bytes(JPG_BYTES)
        target_collision.symlink_to(decoy)
        with self.assertRaises(media_mod.MediaError):
            media_mod.store_attachment_bytes(
                self.sr, "WI-symlink", "shot.png", alt_png, origin="local",
            )

    def test_glab_configured_host_fetches_without_url_env_while_blocking_third_party(self) -> None:
        """[WI-99c2b36e.AC1] Standard glab-configured host downloads media when URL env is unset while rejecting third-party hosts."""
        import io
        downloaded: list[tuple[str, str | None]] = []

        class FakeResp:
            def __init__(self, body: bytes) -> None:
                self._buf = io.BytesIO(body)
                self.headers = {}

            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def opener(req, timeout=30):
            downloaded.append((req.full_url, req.get_header("Private-token")))
            if req.full_url.endswith("/issues/88"):
                return FakeResp(json.dumps({
                    "iid": 88,
                    "web_url": "https://glab.example.com/group/proj/-/issues/88",
                    "description": "![ok](/uploads/sec88/ok.png)\n![bad](https://evil.example/uploads/sec99/bad.png)",
                }).encode())
            if "/issues/88/notes" in req.full_url:
                return FakeResp(b"[]")
            if req.full_url.endswith("/ok.png"):
                return FakeResp(PNG_BYTES)
            raise AssertionError(f"Unexpected download URL: {req.full_url}")

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=True), \
             mock.patch.object(gitlab_media, "_glab_configured_origin", return_value="https://glab.example.com"), \
             mock.patch.object(gitlab_media, "_glab_host_token", return_value="glab-tok"):
            atts, warnings = gitlab_media.fetch_issue_media(
                self.sr, "WI-glab88", ["https://glab.example.com/group/proj/-/issues/88"],
                http_opener=opener,
            )

        self.assertIn(
            ("https://glab.example.com/api/v4/projects/group%2Fproj/uploads/sec88/ok.png", "glab-tok"),
            downloaded,
        )
        self.assertFalse(any("evil.example" in u for u, _ in downloaded))
        by_name = {a["name"]: a for a in atts}
        self.assertTrue(Path(by_name["ok.png"]["local_path"]).is_file())
        self.assertNotIn("local_path", by_name["bad.png"])
        self.assertTrue(any("untrusted" in w for w in warnings))


class CollectorAndCliMediaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-cli-media-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith(("LOOME_", "GIT_"))},
            "HOME": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "LOOME_DATA_DB": str(self.tmp / "data.db"),
            "LOOME_DATA_CLI": str(DATA_CLI),
            "LOOME_STATE_ROOT": str(self.sr),
        }
        subprocess.run(["git", "init", "-q"], cwd=self.repo, env=self.env, check=True)
        (self.repo / "project" / "delivery").mkdir(parents=True)
        (self.repo / "project" / "delivery" / "intake-rules.json").write_text(
            json.dumps({"schema_version": 1, "owner": "alice", "default_priority": "P2", "rules": []}),
            encoding="utf-8",
        )
        (self.repo / ".loome" / "config").mkdir(parents=True)
        (self.repo / ".loome" / "config" / "project.json").write_text(
            json.dumps({
                "paths": {"intake_rules": "project/delivery/intake-rules.json"},
                "delivery": {"project": "demo"},
            }),
            encoding="utf-8",
        )

    def run_delivery(self, *args: str) -> dict:
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), *args],
            cwd=self.repo,
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, f"{args} failed:\n{proc.stdout}\n{proc.stderr}")
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_collect_extracts_media_past_500_chars_and_from_notes(self) -> None:
        """[WI-99c2b36e.AC1] Collector extracts media past 500 chars and from issue notes."""
        collect_mod = load_gitlab_collect()
        long_issue = {
            "title": "UI broken past 500 chars",
            "description": ("intro " * 100) + "\n![late](/uploads/s1/late.png)\n[vid](/uploads/s2/bug.mp4)",
            "labels": ["bug", "P1"],
            "author": {"username": "pm"},
            "assignees": [{"username": "alice"}],
            "references": {"full": "group/proj#90"},
            "web_url": "https://gitlab.example.com/group/proj/-/issues/90",
            "created_at": "2026-12-20T09:00:00Z",
            "user_notes_count": 2,
        }
        notes = [
            {"id": 10, "system": True, "body": "![sys](/uploads/s0/sys.png)"},
            {"id": 11, "system": False, "body": "Extra comment screenshot ![noteimg](/uploads/s3/note.jpg)"},
        ]

        def runner(cmd, **kwargs):
            ep = cmd[2]
            if ep.startswith("issues?"):
                return subprocess.CompletedProcess(cmd, 0, json.dumps([long_issue]), "")
            if "notes?" in ep:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(notes), "")
            return subprocess.CompletedProcess(cmd, 1, "", "err")

        res = collect_mod.collect("alice", runner=runner)
        self.assertEqual(len(res["items"]), 1)
        item = res["items"][0]
        self.assertLessEqual(len(item["summary"]), collect_mod.MAX_SUMMARY_CHARS)
        self.assertIn("attachments:", item["summary"])
        names = [a["name"] for a in item["attachments"]]
        self.assertEqual(names, ["late.png", "bug.mp4", "note.jpg"])

        # Single-call mock runner that errors on notes must still return description attachments cleanly.
        def single_call_runner(cmd, **kwargs):
            if cmd[2].startswith("issues?"):
                return subprocess.CompletedProcess(cmd, 0, json.dumps([long_issue]), "")
            raise RuntimeError("notes endpoint unavailable")

        res2 = collect_mod.collect("alice", runner=single_call_runner)
        self.assertEqual([a["name"] for a in res2["items"][0]["attachments"]], ["late.png", "bug.mp4"])

    def test_cli_attachment_flags_private_sidecar_isolation_and_media_fetch(self) -> None:
        """[WI-99c2b36e.AC3] CLI attachment flags keep attachments on private FB- sidecar and support media fetch."""
        img = self.tmp / "bug.png"
        img.write_bytes(PNG_BYTES)
        img2 = self.tmp / "extra.jpg"
        img2.write_bytes(JPG_BYTES)

        added = self.run_delivery(
            "work-item", "add", "--source", "bot", "--ref", "msg-10", "--title", "UI bug",
            "--type", "bug", "--attachment", str(img), "--no-sync",
        )["data"]
        shown = self.run_delivery("work-item", "show", added["id"], "--no-sync")["data"]
        self.assertEqual(len(shown["attachments"]), 1)
        self.assertEqual(shown["attachments"][0]["name"], "bug.png")
        self.assertTrue(Path(shown["attachments"][0]["local_path"]).is_file())

        # Attachments MUST live ONLY on FB- sidecar, NEVER on shared WI- record!
        db = data_mod.Data(self.env["LOOME_DATA_DB"], no_sync=True)
        wi_rec = db.get(added["id"])
        self.assertNotIn("attachments", wi_rec["data"])
        fb_rec = work_items_mod.load_feedback_for(db, wi_rec)
        self.assertIsNotNone(fb_rec)
        self.assertEqual(len(fb_rec["data"]["attachments"]), 1)

        # attach-report --attachment --link and edit --attachment --link work and stay private.
        self.run_delivery(
            "work-item", "attach-report", added["alias"],
            "--source", "chat", "--ref", "rep-1",
            "--link", "https://example.com/thread/1",
            "--attachment", str(img2), "--no-sync",
        )
        listed = self.run_delivery("work-item", "media", "list", added["alias"], "--no-sync")["data"]
        self.assertEqual(listed["links"], ["https://example.com/thread/1"])
        self.assertEqual(len(listed["attachments"]), 2)
        self.assertTrue(all(a["exists_locally"] for a in listed["attachments"]))

        # Start item (promotes WI- to shared) -> WI- record STILL must not carry attachments.
        self.run_delivery("work-item", "repro", added["alias"], "--evidence", "repro.py", "--by", "alice", "--no-sync")
        self.run_delivery("work-item", "decide", added["alias"], "--decision", "accept", "--priority", "P1", "--auto-start", "--by", "alice", "--no-sync")
        self.run_delivery("work-item", "start", added["alias"], "--by", "alice", "--key", "ui-bug", "--no-sync")
        wi_shared = db.get(added["id"])
        self.assertEqual(wi_shared["data"]["visibility"], "shared")
        self.assertNotIn("attachments", wi_shared["data"])

        # In-progress edit --attachment --link works.
        vid = self.tmp / "trace.mp4"
        vid.write_bytes(MP4_BYTES)
        self.run_delivery(
            "work-item", "edit", added["alias"], "--by", "alice",
            "--link", "https://example.com/thread/2", "--attachment", str(vid), "--no-sync",
        )
        listed2 = self.run_delivery("work-item", "media", "list", added["alias"], "--no-sync")["data"]
        self.assertEqual(len(listed2["attachments"]), 3)
        self.assertIn("https://example.com/thread/2", listed2["links"])

        # Live local HTTP server test for `work-item media fetch`.
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == "/api/v4/projects/group%2Fproj/issues/77":
                    body = json.dumps({
                        "iid": 77,
                        "web_url": f"http://127.0.0.1:{server.server_port}/group/proj/-/issues/77",
                        "description": "Pic: ![pic](/uploads/sec77/remote.png)",
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path.startswith("/api/v4/projects/group%2Fproj/issues/77/notes"):
                    body = json.dumps([
                        {"id": 9, "system": False, "body": "Video: [v](/uploads/sec78/note.mp4)"},
                    ]).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/api/v4/projects/group%2Fproj/uploads/sec77/remote.png":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(PNG_BYTES)
                elif self.path == "/api/v4/projects/group%2Fproj/uploads/sec78/note.mp4":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(MP4_BYTES)
                else:
                    self.send_response(404)
                    self.end_headers()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        base_url = f"http://127.0.0.1:{server.server_port}"
        gl_item = self.run_delivery(
            "work-item", "add", "--source", "gitlab", "--ref", "group/proj#77",
            "--title", "Remote media", "--link", f"{base_url}/group/proj/-/issues/77", "--no-sync",
        )["data"]
        self.env["GITLAB_URL"] = base_url
        self.env["GITLAB_TOKEN"] = "local-test-token"
        fetched = self.run_delivery("work-item", "media", "fetch", gl_item["alias"], "--no-sync")["data"]
        self.assertEqual(fetched["warnings"], [])
        self.assertEqual([a["name"] for a in fetched["attachments"]], ["remote.png", "note.mp4"])
        self.assertTrue(all(a["exists_locally"] for a in fetched["attachments"]))
        self.assertTrue(Path(fetched["attachments_dir"]).is_dir())

    def test_conflict_dedup_and_media_fetch_preserve_attachments(self) -> None:
        """[WI-99c2b36e.AC3] Conflict dedup in add() and concurrent mutations in media_fetch() preserve attachments."""
        with mock.patch.dict(os.environ, self.env):
            db = data_mod.Data(self.env["LOOME_DATA_DB"], no_sync=True)
            rules = work_items_mod.load_rules(self.repo / "project" / "delivery" / "intake-rules.json")
            q = work_items_mod.WorkItems(db, "demo", rules, state_root=self.sr)
            base = q.add(SimpleNamespace(
                source="bot", ref="conflict-ref", title="Initial", summary="",
                requester="alice", assignee="alice", type="bug", kind=None, repo=[],
                priority="P2", link=[], attachment=[],
                received_at=None, due=None, trigger=None, derived_from=[], depends_on=[],
                subject_version=None, bucket=None, channel_origin=None, callback=[], input_id=None, by="alice",
            ))
            extra_img = self.tmp / "conflict.png"
            extra_img.write_bytes(PNG_BYTES)
            orig_all = q.all
            orig_add = q.data.add

            def conflict_on_wi(kind, *args, **kwargs):
                if kind == "work_item":
                    raise work_items_mod.DataError("conflict", "dup", 1)
                return orig_add(kind, *args, **kwargs)

            with mock.patch.object(q, "all", side_effect=[[], orig_all()]):
                with mock.patch.object(q.data, "add", side_effect=conflict_on_wi):
                    dup_res = q.add(SimpleNamespace(
                        source="bot", ref="conflict-ref", title="Initial", summary="",
                        requester="alice", assignee="alice", type="bug", kind=None, repo=[],
                        priority="P2", link=[], attachment=[str(extra_img)],
                        received_at=None, due=None, trigger=None, derived_from=[], depends_on=[],
                        subject_version=None, bucket=None, channel_origin=None, callback=[], input_id=None, by="alice",
                    ))
            self.assertTrue(dup_res["duplicate_ref"])
            self.assertEqual(dup_res["id"], base["id"])
            listed = q.media_list(base["id"])
            self.assertEqual([a["name"] for a in listed["attachments"]], ["conflict.png"])

            # media_fetch must preserve concurrently added valid attachments on FB-.
            conc_img = self.tmp / "concurrent.jpg"
            conc_img.write_bytes(JPG_BYTES)
            orig_materialize = work_items_mod.media_mod.materialize_for_item

            def racing_materialize(*args, **kwargs):
                q.edit(SimpleNamespace(
                    id=base["id"], by="alice", source_ref=None, title=None, type=None, repo=None,
                    due=None, assignee=None, note=None, review=False,
                    link=[], attachment=[str(conc_img)],
                ))
                return orig_materialize(*args, **kwargs)

            with mock.patch.object(work_items_mod.media_mod, "materialize_for_item", side_effect=racing_materialize):
                q.media_fetch(base["id"])
            names_after = {a["name"] for a in q.media_list(base["id"])["attachments"]}
            self.assertEqual(names_after, {"conflict.png", "concurrent.jpg"})


class AutopilotAndRunnerMediaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-ap-media-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.env_patch = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "LOOME_STATE_ROOT": str(self.sr),
            "LOOME_DATA_DB": str(self.tmp / "data.db"),
            "LOOME_DATA_CLI": str(DATA_CLI),
        })
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo, check=True)
        (self.repo / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"], cwd=self.repo, check=True)
        origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        subprocess.run(["git", "remote", "add", "origin", str(origin)], cwd=self.repo, check=True)
        subprocess.run(["git", "push", "-q", "-u", "origin", "main"], cwd=self.repo, check=True)
        subprocess.run(["git", "remote", "set-head", "origin", "main"], cwd=self.repo, check=True)
        (self.repo / "project" / "delivery").mkdir(parents=True)
        (self.repo / "project" / "delivery" / "intake-rules.json").write_text(
            json.dumps({"schema_version": 1, "owner": "alice", "default_priority": "P1", "rules": []}),
            encoding="utf-8",
        )
        (self.repo / ".loome" / "config").mkdir(parents=True)
        (self.repo / ".loome" / "config" / "project.json").write_text(
            json.dumps({
                "paths": {"intake_rules": "project/delivery/intake-rules.json"},
                "delivery": {"project": "demo", "repositories": {"demo": {"path": str(self.repo)}}},
            }),
            encoding="utf-8",
        )

    def test_ready_repro_prep_pending_and_autopilot_prompts_include_media_and_read_only_dirs(self) -> None:
        """[WI-99c2b36e.AC4] Autopilot prep/repro/implement include links, attachments, and read_only_dirs across runners."""
        img = self.tmp / "shot.png"
        img.write_bytes(PNG_BYTES)
        db = data_mod.Data(str(self.tmp / "data.db"), no_sync=True)
        rules = work_items_mod.load_rules(self.repo / "project" / "delivery" / "intake-rules.json")
        q = work_items_mod.WorkItems(db, "demo", rules, state_root=self.sr)

        item_res = q.add(SimpleNamespace(
            source="bot", ref="m-1", title="Attached bug", summary="Check screenshot",
            requester="alice", assignee="alice", type="bug", kind=None, repo=[],
            priority="P1", link=["https://example.com/issue/1"], attachment=[str(img)],
            received_at=None, due=None, trigger=None, derived_from=[], depends_on=[],
            subject_version=None, bucket=None, channel_origin=None, callback=[], input_id=None, by="alice",
        ))
        hooks = delivery_mod.autopilot_hooks(SimpleNamespace(
            config=str(self.repo / ".loome" / "config" / "project.json"),
            db=str(self.tmp / "data.db"),
        ))

        prep_rows = hooks["intake_prep_pending"]()
        self.assertEqual(len(prep_rows), 1)
        self.assertEqual(prep_rows[0]["links"], ["https://example.com/issue/1"])
        self.assertEqual(prep_rows[0]["attachments"][0]["name"], "shot.png")

        # Mark repro queued/asked so repro_pending includes it, and also record repro+accept for ready().
        store = RunStore(default_db_path(self.sr))
        out = {"started": [], "skipped": [], "warnings": [], "errors": [], "t2_exceptions": [], "manual": []}
        ctx = autopilot._Ctx(
            self.sr, store, {"enabled": True}, None, None,
            lambda args, name: os.getpid(),
            hooks["intake_start"], hooks["resolve_repo"], hooks["intake_ready"],
            None, dt.datetime.now(dt.timezone.utc), out,
            intake_repro_pending=hooks["intake_repro_pending"],
            project_root=hooks["project_root"],
            intake_prep_pending=hooks["intake_prep_pending"],
            available_repos=hooks["available_repos"],
        )

        # 1. Prep row
        store.create_run("r-prep", kind="background", status="queued", work_item_ref=item_res["id"],
                         task_type="research", start_args={"autopilot": {"prep": prep_rows[0]}})
        sa_prep = dict(store.get_run("r-prep")["start_args"])
        autopilot._prepare_prep_row(ctx, store.get_run("r-prep"), sa_prep)
        prep_prompt = Path(sa_prep["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("https://example.com/issue/1", prep_prompt)
        self.assertIn("shot.png", prep_prompt)
        self.assertIn("file-read tool", prep_prompt)
        self.assertEqual(sa_prep["read_only_dirs"], [str(media_mod.attachments_dir_for(self.sr, item_res["alias"]).resolve())])

        # Verify RunnerRequest & all 3 runners mount validated read_only_dirs in live autopilot prep (restricted=True):
        req_ro = quota_runs._start_request({**sa_prep, "write_access": False}, prep_prompt, None)
        self.assertTrue(req_ro.restricted)
        self.assertEqual(req_ro.read_only_dirs, (Path(sa_prep["read_only_dirs"][0]),))
        agy_argv = agy_runner.AgyRunner().build_argv(req_ro, binary="/bin/agy")
        self.assertIn("--add-dir", agy_argv)
        self.assertEqual(agy_argv[agy_argv.index("--add-dir") + 1], sa_prep["read_only_dirs"][0])
        agy_settings = json.loads(agy_argv[agy_argv.index("--settings") + 1])
        self.assertEqual(agy_settings["permissions"]["allow"], [f"read_file({Path(sa_prep['read_only_dirs'][0]).resolve()})"])
        self.assertIn("command(regex:.*)", agy_settings["permissions"]["deny"])

        claude_argv = claude_runner.ClaudeRunner().build_argv(req_ro, binary="/bin/claude")
        self.assertIn("--add-dir", claude_argv)
        self.assertEqual(claude_argv[claude_argv.index("--add-dir") + 1], sa_prep["read_only_dirs"][0])

        # CodexRunner accepts read_only_dirs in read-only mode while still rejecting writable add_dirs.
        codex_argv = codex_runner.CodexRunner().build_argv(req_ro, binary="codex")
        self.assertEqual(codex_argv[codex_argv.index("--sandbox") + 1], "read-only")
        with self.assertRaises(UnsupportedRequest):
            codex_runner.CodexRunner().build_argv(
                RunnerRequest(prompt="p", cwd=Path("/w"), write_access=False, add_dirs=(Path("/x"),)),
                binary="codex",
            )

        # 2. Repro row
        q.decide(SimpleNamespace(
            id=item_res["id"], decision="accept", by="alice", priority="P1", reason=None,
            duplicate_of=None, auto_start=True, due=None, revisit_at=None, trigger=None,
            clear_trigger=False, waiting_on=None, repro=None, queue_repro=True, fixed_in=None,
        ))
        repro_rows = hooks["intake_repro_pending"]()
        self.assertEqual(len(repro_rows), 1)
        self.assertEqual(repro_rows[0]["attachments"][0]["name"], "shot.png")
        store.create_run("r-repro", kind="background", status="queued", work_item_ref=item_res["id"],
                         task_type="repro", start_args={"autopilot": {"repro": repro_rows[0]}})
        sa_repro = dict(store.get_run("r-repro")["start_args"])
        autopilot._prepare_repro_row(ctx, store.get_run("r-repro"), sa_repro)
        repro_prompt = Path(sa_repro["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("https://example.com/issue/1", repro_prompt)
        self.assertIn("shot.png", repro_prompt)
        self.assertEqual(sa_repro["read_only_dirs"], [str(media_mod.attachments_dir_for(self.sr, item_res["alias"]).resolve())])

        # 3. Implement row via ready() + _launch_implement_candidate (which runs _prepare_item_row)
        q.repro(SimpleNamespace(id=item_res["id"], evidence="test_fail.py", by="alice"))
        ready_rows = hooks["intake_ready"]()
        self.assertEqual(len(ready_rows), 1)
        self.assertEqual(ready_rows[0]["links"], ["https://example.com/issue/1"])
        self.assertEqual(ready_rows[0]["attachments"][0]["name"], "shot.png")

        launched: list[tuple[list[str], str]] = []
        ctx.launcher = lambda args, name: (launched.append((args, name)), os.getpid())[1]
        ctx.sched_cfg = None
        ctx.cfg = {"enabled": True, "slots": {"background": 4}}
        impl_res = autopilot._launch_implement_candidate(ctx, ready_rows[0])
        self.assertEqual(impl_res, "started")
        impl_run_sa = store.get_run(launched[-1][1])["start_args"]
        self.assertEqual(impl_run_sa["autopilot"]["item"]["links"], ["https://example.com/issue/1"])
        self.assertEqual(impl_run_sa["autopilot"]["item"]["attachments"][0]["name"], "shot.png")
        self.assertEqual(impl_run_sa["read_only_dirs"], [str(media_mod.attachments_dir_for(self.sr, item_res["alias"]).resolve())])
        impl_prompt = Path(impl_run_sa["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("https://example.com/issue/1", impl_prompt)
        self.assertIn("shot.png", impl_prompt)

        # Uncontained local_path/preview_path is stripped on input and on media_list.
        _, cleaned_dicts = q._validate_attachments_input([{
            "name": "x.png", "kind": "image", "local_path": "/etc/passwd", "preview_path": "/etc/hosts",
        }])
        self.assertNotIn("local_path", cleaned_dicts[0])
        self.assertNotIn("preview_path", cleaned_dicts[0])

        spoof = q.add(SimpleNamespace(
            source="bot", ref="m-spoof", title="Spoofed local_path", summary="",
            requester="alice", assignee="alice", type="bug", kind=None, repo=[],
            priority="P2", link=[], attachments=[{
                "name": "spoof.png", "kind": "image", "local_path": "/etc/passwd",
            }],
            received_at=None, due=None, trigger=None, derived_from=[], depends_on=[],
            subject_version=None, bucket=None, channel_origin=None, callback=[], input_id=None, by="alice",
        ))
        ml = q.media_list(spoof["id"])
        self.assertFalse(ml["attachments"][0]["exists_locally"])
        self.assertNotIn("local_path", ml["attachments"][0])

        # AgyRunner and ClaudeRunner must omit rejected/sensitive/ancestor/symlink/non-dir
        # read_only_dirs from BOTH permissions.allow AND --add-dir (regardless of restricted).
        secrets_file = self.home / ".loome" / "secrets.env"
        secrets_file.parent.mkdir(parents=True, exist_ok=True)
        secrets_file.write_text("SECRET=1\n", encoding="utf-8")
        ssh_dir = self.home / ".ssh"
        ssh_dir.mkdir(parents=True, exist_ok=True)
        loome_dir = self.home / ".loome"
        real_ok = self.tmp / "real-ok-dir"
        real_ok.mkdir()
        sym_dir = self.tmp / "sym-dir"
        sym_dir.symlink_to(real_ok)
        for restr in (False, True):
            bad_ro_req = RunnerRequest(
                prompt="p", cwd=self.repo, write_access=False, restricted=restr,
                read_only_dirs=(secrets_file, ssh_dir, loome_dir, sym_dir, self.home, Path("/")),
            )
            bad_agy_argv = agy_runner.AgyRunner().build_argv(bad_ro_req, binary="/bin/agy")
            self.assertNotIn("--add-dir", bad_agy_argv)
            bad_settings = json.loads(bad_agy_argv[bad_agy_argv.index("--settings") + 1])
            self.assertEqual(bad_settings["permissions"]["allow"], [])

            bad_claude_argv = claude_runner.ClaudeRunner().build_argv(bad_ro_req, binary="/bin/claude")
            self.assertNotIn("--add-dir", bad_claude_argv)

        # restricted=True with read_only_dirs=() (apply_review boundary): permissions.allow == [] and zero --add-dir.
        restr_empty_req = RunnerRequest(
            prompt="p", cwd=self.repo, write_access=False, restricted=True,
            read_only_dirs=(),
        )
        restr_empty_agy = agy_runner.AgyRunner().build_argv(restr_empty_req, binary="/bin/agy")
        self.assertNotIn("--add-dir", restr_empty_agy)
        restr_empty_settings = json.loads(restr_empty_agy[restr_empty_agy.index("--settings") + 1])
        self.assertEqual(restr_empty_settings["permissions"]["allow"], [])
        restr_empty_claude = claude_runner.ClaudeRunner().build_argv(restr_empty_req, binary="/bin/claude")
        self.assertNotIn("--add-dir", restr_empty_claude)

        # restricted=True with mixed (valid att_dir + rejected secrets_file/ssh/symlink) mounts ONLY valid dir.
        resolved_ok = real_ok.resolve()
        restr_mixed_req = RunnerRequest(
            prompt="p", cwd=self.repo, write_access=False, restricted=True,
            read_only_dirs=(real_ok, secrets_file, ssh_dir, sym_dir),
        )
        mixed_agy = agy_runner.AgyRunner().build_argv(restr_mixed_req, binary="/bin/agy")
        mixed_add_dirs = [mixed_agy[i + 1] for i, a in enumerate(mixed_agy) if a == "--add-dir"]
        self.assertEqual(mixed_add_dirs, [str(resolved_ok)])
        mixed_settings = json.loads(mixed_agy[mixed_agy.index("--settings") + 1])
        self.assertEqual(mixed_settings["permissions"]["allow"], [f"read_file({resolved_ok})"])

        mixed_claude = claude_runner.ClaudeRunner().build_argv(restr_mixed_req, binary="/bin/claude")
        mixed_claude_dirs = [mixed_claude[i + 1] for i, a in enumerate(mixed_claude) if a == "--add-dir"]
        self.assertEqual(mixed_claude_dirs, [str(resolved_ok)])

        # write_access=True with restricted=True (live autopilot repro/implement via _start_request) mounts ONLY
        # validated read_only_dirs and enforces write-deny rules on both AgyRunner and ClaudeRunner.
        rw_req = RunnerRequest(
            prompt="p", cwd=self.repo, write_access=True, restricted=True,
            read_only_dirs=(real_ok, secrets_file),
        )
        rw_agy_argv = agy_runner.AgyRunner().build_argv(rw_req, binary="/bin/agy")
        rw_agy_dirs = [rw_agy_argv[i + 1] for i, a in enumerate(rw_agy_argv) if a == "--add-dir"]
        self.assertEqual(rw_agy_dirs, [str(resolved_ok)])
        rw_settings = json.loads(rw_agy_argv[rw_agy_argv.index("--settings") + 1])
        self.assertIn(f"write_file({resolved_ok})", rw_settings["permissions"]["deny"])
        self.assertNotIn("allow", rw_settings["permissions"])

        rw_claude_argv = claude_runner.ClaudeRunner().build_argv(rw_req, binary="/bin/claude")
        rw_claude_dirs = [rw_claude_argv[i + 1] for i, a in enumerate(rw_claude_argv) if a == "--add-dir"]
        self.assertEqual(rw_claude_dirs, [str(resolved_ok)])
        disallowed = rw_claude_argv[rw_claude_argv.index("--disallowedTools") + 1]
        posix_ok = resolved_ok.as_posix().lstrip("/")
        self.assertIn(f"Edit(/{posix_ok}/**)", disallowed)
        self.assertIn(f"Write(/{posix_ok}/**)", disallowed)

    def test_ref_only_gitlab_item_propagates_source_and_ref_through_ready_repro_and_launch(self) -> None:
        """[WI-99c2b36e.AC4] Ref-only GitLab items propagate source and ref into ready, repro_pending, and launched candidates."""
        db = data_mod.Data(str(self.tmp / "data.db"), no_sync=True)
        rules = work_items_mod.load_rules(self.repo / "project" / "delivery" / "intake-rules.json")
        q = work_items_mod.WorkItems(db, "demo", rules, state_root=self.sr)
        hooks = delivery_mod.autopilot_hooks(SimpleNamespace(
            config=str(self.repo / ".loome" / "config" / "project.json"),
            db=str(self.tmp / "data.db"),
        ))
        ref_item = q.add(SimpleNamespace(
            source="gitlab", ref="group/proj#42", title="Ref-only GitLab bug", summary="",
            requester="alice", assignee="alice", type="bug", kind=None, repo=[],
            priority="P1", link=[], attachment=[],
            received_at=None, due=None, trigger=None, derived_from=[], depends_on=[],
            subject_version=None, bucket=None, channel_origin=None, callback=[], input_id=None, by="alice",
        ))
        q.decide(SimpleNamespace(
            id=ref_item["id"], decision="accept", by="alice", priority="P1", reason=None,
            duplicate_of=None, auto_start=True, due=None, revisit_at=None, trigger=None,
            clear_trigger=False, waiting_on=None, repro=None, queue_repro=True, fixed_in=None,
        ))
        repro_rows = hooks["intake_repro_pending"]()
        self.assertEqual(len(repro_rows), 1)
        self.assertEqual(repro_rows[0]["source"], "gitlab")
        self.assertEqual(repro_rows[0]["ref"], "group/proj#42")

        store = RunStore(default_db_path(self.sr))
        out = {"started": [], "skipped": [], "warnings": [], "errors": [], "t2_exceptions": [], "manual": []}
        ctx = autopilot._Ctx(
            self.sr, store, {"enabled": True, "slots": {"background": 4}}, None, None,
            lambda args, name: os.getpid(),
            hooks["intake_start"], hooks["resolve_repo"], hooks["intake_ready"],
            None, dt.datetime.now(dt.timezone.utc), out,
            intake_repro_pending=hooks["intake_repro_pending"],
            project_root=hooks["project_root"],
            intake_prep_pending=hooks["intake_prep_pending"],
            available_repos=hooks["available_repos"],
        )
        self.assertEqual(autopilot._launch_repro_candidate(ctx, repro_rows[0], {}), "started")
        repro_run = store.list_runs()[0]
        self.assertEqual(repro_run["start_args"]["autopilot"]["repro"]["source"], "gitlab")
        self.assertEqual(repro_run["start_args"]["autopilot"]["repro"]["ref"], "group/proj#42")

        q.repro(SimpleNamespace(id=ref_item["id"], evidence="repro.py", by="alice"))
        ready_rows = hooks["intake_ready"]()
        self.assertEqual(len(ready_rows), 1)
        self.assertEqual(ready_rows[0]["source"], "gitlab")
        self.assertEqual(ready_rows[0]["ref"], "group/proj#42")

        self.assertEqual(autopilot._launch_implement_candidate(ctx, ready_rows[0]), "started")
        impl_runs = [r for r in store.list_runs() if r["task_type"] != "repro"]
        self.assertEqual(impl_runs[0]["start_args"]["autopilot"]["item"]["source"], "gitlab")
        self.assertEqual(impl_runs[0]["start_args"]["autopilot"]["item"]["ref"], "group/proj#42")


if __name__ == "__main__":
    unittest.main()
