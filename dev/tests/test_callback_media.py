"""Tests for post-fix verification screenshots on completion callbacks (D-abeab6d2).

Covers:
1. Strict role separation (`role="input"` vs `role="verification"`) — input screenshots never attached.
2. `list_verification_images` & `resolve_media_file` containment, symlink rejection, SHA-256 verification.
3. G1 scanning of media `name`/`alt`, G3 `payload_hash` coverage, and `public_oss` hard-block.
4. `run_outcome.py` `screenshots` parsing + `autopilot._ingest_outcome_screenshots` before worktree removal.
5. `relay.enqueue` staging (<=3 images, <=1 MiB cap) + `ack_relay(status="sent")` pruning.
6. GitLab REST multipart `upload_file` + `handler.deliver` markdown embedding + partial upload fallback.
7. TAPD MCP `upload_image` (`status==1`, `html_code` embedding) + failure fallback.
8. DingTalk `sender.send` `--as=bot --msg-type=file` follow-up commands + refusal on `--as=user`.
9. Orphan-branch `loome/relay-media` sync: push from host A -> pull on host B -> ack prunes, `main` clean.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
DW_DIR = REPO / "core" / "delivery-workflow"
INSTALL_DIR = REPO / "install"
for p in (str(REPO), str(DW_DIR), str(INSTALL_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import autopilot as autopilot_mod  # noqa: E402
import callbacks as callbacks_mod  # noqa: E402
import media as media_mod  # noqa: E402
import run_outcome as run_outcome_mod  # noqa: E402
from adapters.dingtalk.handoff import sender as dt_sender  # noqa: E402
from adapters.gitlab.callback import handler as gl_handler  # noqa: E402
from adapters.gitlab.handoff import sender as gl_sender  # noqa: E402
from adapters.tapd.callback import handler as tapd_handler  # noqa: E402
from core.handoff import drafts as handoff_drafts  # noqa: E402
from core.handoff import relay as callback_relay  # noqa: E402
from loome_install import sync as sync_mod  # noqa: E402

# Minimal valid 1x1 PNG bytes.
VALID_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)
VALID_PNG_2 = VALID_PNG + b"\x00"


def _make_git_repo(path: Path, *, bare: bool = False) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    cmd = ["git", "init", "-b", "main"]
    if bare:
        cmd.append("--bare")
    subprocess.run(cmd + [str(path)], check=True, capture_output=True)
    if not bare:
        subprocess.run(["git", "-C", str(path), "config", "user.name", "Test User"], check=True)
        subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
    return path


class _FakeScope:
    """Minimal Scope-like object pointing at an isolated fake state_root."""

    def __init__(self, root: Path, state_root: Path):
        self.root = root
        self.state_root = state_root
        self.kind = "user"
        self.env_id = "test"
        self.name = "user"


class TestCallbackMedia(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="loome-cb-media-")
        self.tmp = Path(self._td.name)
        self.sr = self.tmp / "state"
        self.sr.mkdir(parents=True, exist_ok=True)
        self.fake_home = self.tmp / "home"
        self.fake_codex_home = self.tmp / "codex_home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self.fake_codex_home.mkdir(parents=True, exist_ok=True)
        self._env_patch = mock.patch.dict(os.environ, {
            "HOME": str(self.fake_home),
            "CODEX_HOME": str(self.fake_codex_home),
            "LOOME_STATE_ROOT": str(self.sr),
        })
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._td.cleanup()

    def _store_img(self, item_ref: str, name: str, data: bytes = VALID_PNG, *, role: str = "input", alt: str | None = None) -> dict:
        return media_mod.store_attachment_bytes(self.sr, item_ref, name, data, role=role, alt=alt)

    def test_role_separation_and_payload_descriptor(self) -> None:
        item_ref = "WI-abcd1234"
        inp = self._store_img(item_ref, "bug-input.png", VALID_PNG, role="input")
        # Legacy record without role must also be treated as input.
        legacy = dict(inp)
        legacy.pop("role", None)
        ver = self._store_img(item_ref, "verify-01.png", VALID_PNG_2, role="verification", alt="Fixed header")

        # list_verification_images returns ONLY role=verification, without raw local_path.
        descs = media_mod.list_verification_images(self.sr, item_ref, [inp, legacy, ver])
        self.assertEqual(len(descs), 1)
        d = descs[0]
        self.assertEqual(d["item_ref"], item_ref)
        self.assertEqual(d["name"], "verify-01.png")
        self.assertEqual(d["role"], "verification")
        self.assertEqual(d["mime"], "image/png")
        self.assertEqual(d["alt"], "Fixed header")
        self.assertEqual(d["sha256"], hashlib.sha256(VALID_PNG_2).hexdigest())
        self.assertNotIn("local_path", d)

        # build_completion_payload exposes media + had_input_images
        item = {"id": item_ref, "alias": item_ref, "title": "Fix header", "attachments": [inp, ver]}
        payload = callbacks_mod.build_completion_payload("work_item.done", item, state_root=self.sr)
        self.assertTrue(payload["had_input_images"])
        self.assertEqual(len(payload["media"]), 1)
        self.assertEqual(payload["media"][0]["name"], "verify-01.png")

        # Without input images, had_input_images is False
        item_no_inp = {"id": item_ref, "alias": item_ref, "title": "Fix header", "attachments": [ver]}
        payload2 = callbacks_mod.build_completion_payload("work_item.done", item_no_inp, state_root=self.sr)
        self.assertFalse(payload2["had_input_images"])

    def test_resolve_media_file_blocks_traversal_symlink_and_bad_sha(self) -> None:
        item_ref = "WI-sec12345"
        ver = self._store_img(item_ref, "verify-ok.png", VALID_PNG, role="verification")
        desc = media_mod.list_verification_images(self.sr, item_ref, [ver])[0]

        self.assertIsNotNone(media_mod.resolve_media_file(self.sr, desc))
        self.assertIsNone(media_mod.resolve_media_file(self.sr, {**desc, "name": "../verify-ok.png"}))
        self.assertIsNone(media_mod.resolve_media_file(self.sr, {**desc, "name": ".hidden.png"}))
        self.assertIsNone(media_mod.resolve_media_file(self.sr, {**desc, "sha256": "0" * 64}))
        self.assertIsNone(media_mod.resolve_media_file(self.sr, {**desc, "role": "input"}))

        # Real symlink inside attachments dir must be rejected
        outside = self.tmp / "outside.png"
        outside.write_bytes(VALID_PNG)
        sym_name = "sym-link.png"
        sym_path = Path(ver["local_path"]).parent / sym_name
        os.symlink(outside, sym_path)
        self.assertIsNone(media_mod.resolve_media_file(self.sr, {
            **desc, "name": sym_name, "sha256": hashlib.sha256(VALID_PNG).hexdigest(),
        }))

    def test_draft_g1_g3_and_public_oss_hard_block(self) -> None:
        item_ref = "WI-gate1234"
        ver = self._store_img(item_ref, "verify-01.png", VALID_PNG, role="verification", alt="All green")
        desc = media_mod.list_verification_images(self.sr, item_ref, [ver])[0]
        cfg = {"allowed_targets": {"adapters": ["gitlab"], "repos": ["group/proj"]}}

        # G3: payload_hash changes when media changes
        d1 = handoff_drafts.create_draft(
            self.sr, adapter="gitlab", target_kind="issue", target="group/proj#1",
            body="Done.", trust_zone="internal_git", media=[desc], handoff_cfg=cfg,
        )
        d2 = handoff_drafts.create_draft(
            self.sr, adapter="gitlab", target_kind="issue", target="group/proj#1",
            body="Done.", trust_zone="internal_git", media=None, handoff_cfg=cfg,
        )
        self.assertNotEqual(d1["payload_sha256"], d2["payload_sha256"])
        self.assertTrue(d1["g1_scan"]["clean"])

        # G1 scans media alt/name
        bad_desc = {**desc, "alt": "token=ghp_1234567890abcdefghijklmnopqrstuvwxyz"}
        d_secret = handoff_drafts.create_draft(
            self.sr, adapter="gitlab", target_kind="issue", target="group/proj#1",
            body="Done.", trust_zone="internal_git", media=[bad_desc], handoff_cfg=cfg,
        )
        self.assertFalse(d_secret["g1_scan"]["clean"])

        # public_oss hard-blocks media in create_draft and send_draft
        d_oss = handoff_drafts.create_draft(
            self.sr, adapter="gitlab", target_kind="issue", target="group/proj#1",
            body="Done.", trust_zone="public_oss", media=[desc], handoff_cfg=cfg,
        )
        self.assertFalse(d_oss["g1_scan"]["clean"])
        self.assertIn("public_oss_media_forbidden", d_oss["g1_scan"]["findings"])
        with self.assertRaises(handoff_drafts.HandoffError):
            handoff_drafts.send_draft(
                self.sr, d_oss["id"], confirm=True, sha256=d_oss["payload_sha256"],
                sender=lambda *a, **kw: {"ok": True}, handoff_cfg=cfg,
            )

        # public_oss hard-blocks media in relay.enqueue
        with self.assertRaises(callback_relay.RelayError) as ctx:
            callback_relay.enqueue(
                self.sr, adapter="gitlab", target_kind="issue", target="group/proj#1",
                body="Done.", trust_zone="public_oss", mode="draft", media=[desc], handoff_cfg=cfg,
            )
        self.assertEqual(ctx.exception.code, "trust_zone_violation")

    def test_run_outcome_screenshots_and_autopilot_ingestion(self) -> None:
        cleaned = run_outcome_mod.clean({
            "outcome": "done",
            "summary": "Fixed UI",
            "left": [],
            "screenshots": ["shots/after.png", "../evil.png", "/abs/path.png", "shots/after.png"],
        })
        self.assertIsNotNone(cleaned)
        assert cleaned is not None
        self.assertEqual(cleaned["screenshots"], ["shots/after.png"])

        wt = self.tmp / "wt"
        (wt / "shots").mkdir(parents=True)
        (wt / "shots" / "after.png").write_bytes(VALID_PNG)
        row = {"run_id": "run-1", "worktree": str(wt), "work_item_ref": "WI-ui0001"}
        ap = {"item": {"id": "WI-ui0001", "alias": "WI-ui0001"}, "outcome": cleaned}
        out: dict = {"warnings": []}
        ingested = autopilot_mod._ingest_outcome_screenshots(self.sr, row, ap, out)
        self.assertEqual(len(ingested), 1)
        self.assertEqual(ingested[0]["role"], "verification")
        self.assertEqual(ingested[0]["origin"], "post_fix")
        self.assertTrue(Path(ingested[0]["local_path"]).is_file())

    def test_gitlab_upload_file_and_handler_deliver_with_graceful_fallback(self) -> None:
        item_ref = "WI-gl1234"
        v1 = self._store_img(item_ref, "ok.png", VALID_PNG, role="verification")
        v2 = self._store_img(item_ref, "fail.png", VALID_PNG_2, role="verification")
        descs = media_mod.list_verification_images(self.sr, item_ref, [v1, v2])

        # Test GitLabRestClient.upload_file multipart request
        seen_reqs = []

        def _fake_urlopen(req, timeout=30):
            seen_reqs.append(req)
            resp = mock.MagicMock()
            resp.read.return_value = json.dumps({
                "alt": "ok",
                "url": "/uploads/abc/ok.png",
                "full_path": "/g/p/uploads/abc/ok.png",
                "markdown": "![ok](/uploads/abc/ok.png)",
            }).encode("utf-8")
            resp.__enter__.return_value = resp
            return resp

        client = gl_sender.GitLabRestClient("https://gitlab.example.com", "tok123", urlopen_fn=_fake_urlopen)
        up = client.upload_file(project_id="group/proj", file_path=v1["local_path"])
        self.assertEqual(up["markdown"], "![ok](/uploads/abc/ok.png)")
        self.assertIn("multipart/form-data", seen_reqs[0].headers["Content-type"])
        self.assertIn(b"filename=\"ok.png\"", seen_reqs[0].data)

        # Test handler.deliver partial failure graceful degradation
        class _PartialClient:
            def __init__(self):
                self.notes = []

            def upload_file(self, *, project_id, file_path):
                if Path(file_path).name == "fail.png":
                    raise RuntimeError("upload 500")
                return {"markdown": "![ok](/uploads/abc/ok.png)", "url": "/uploads/abc/ok.png"}

            def create_issue_note(self, *, project_id, issue_iid, body):
                self.notes.append(body)
                return {"id": 42}

        pc = _PartialClient()
        draft = {
            "target": "group/proj#7",
            "body": "Fix complete.",
            "media": descs,
            "metadata": {"target_meta": {"project": "group/proj", "iid": 7}},
        }
        res = gl_handler.deliver(draft, client=pc, state_root=self.sr)
        self.assertTrue(res["ok"])
        self.assertEqual(res["media_sent"], ["ok.png"])
        self.assertEqual(res["media_failed"], ["fail.png"])
        self.assertIn("#### Verification Screenshots", pc.notes[0])
        self.assertIn("![ok](/uploads/abc/ok.png)", pc.notes[0])
        self.assertIn("fail.png", pc.notes[0])

    def test_tapd_handler_deliver_upload_image_and_fallback(self) -> None:
        item_ref = "WI-tp1234"
        v1 = self._store_img(item_ref, "ok.png", VALID_PNG, role="verification")
        v2 = self._store_img(item_ref, "bad.png", VALID_PNG_2, role="verification")
        descs = media_mod.list_verification_images(self.sr, item_ref, [v1, v2])

        class _TapdClient:
            def __init__(self):
                self.comments = []

            def upload_image(self, *, workspace_id, options):
                if Path(options["file_path"]).name == "bad.png":
                    return {"status": 0, "info": "failed"}
                return {"status": 1, "data": {"html_code": '<img src="/tfl/captures/ok.png" />'}}

            def create_comments(self, *, workspace_id, options):
                self.comments.append(options["description"])
                return {"id": "c-1"}

        tc = _TapdClient()
        draft = {
            "target": "12345:bug:999",
            "body": "Bug fixed.",
            "media": descs,
            "metadata": {"target_meta": {"workspace_id": "12345", "entity_type": "bug", "entity_id": "999"}},
        }
        res = tapd_handler.deliver(draft, client=tc, state_root=self.sr)
        self.assertTrue(res["ok"])
        self.assertEqual(res["media_sent"], ["ok.png"])
        self.assertEqual(res["media_failed"], ["bad.png"])
        self.assertIn('<img src="/tfl/captures/ok.png" />', tc.comments[0])
        self.assertIn("bad.png", tc.comments[0])

    def test_dingtalk_sender_bot_only_media_followup(self) -> None:
        item_ref = "WI-dt1234"
        v1 = self._store_img(item_ref, "shot.png", VALID_PNG, role="verification")
        descs = media_mod.list_verification_images(self.sr, item_ref, [v1])
        calls = []

        def _fake_run(cmd, **kw):
            calls.append((cmd, kw.get("cwd")))
            return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true, "processQueryKey": "pq1"}', stderr="")

        draft = {"target_kind": "group", "target": "cid123", "body": "Done.", "media": descs}
        # Bot mode sends text + follow-up --msg-type=file with cwd=file.parent
        res_bot = dt_sender.send(
            draft, run_cmd=_fake_run, dws_bin="dws", send_mode="bot", robot_code="rob1", state_root=self.sr,
        )
        self.assertTrue(res_bot["ok"])
        self.assertEqual(res_bot["media_sent"], ["shot.png"])
        self.assertEqual(len(calls), 2)
        self.assertIn("--msg-type=file", calls[1][0])
        self.assertIn("--file=./shot.png", calls[1][0])
        self.assertEqual(Path(calls[1][1]).resolve(), Path(v1["local_path"]).parent.resolve())

        # User mode MUST NOT send images
        calls.clear()
        res_user = dt_sender.send(
            draft, run_cmd=_fake_run, dws_bin="dws", send_mode="user", state_root=self.sr,
        )
        self.assertTrue(res_user["ok"])
        self.assertNotIn("media_sent", res_user)
        self.assertEqual(len(calls), 1)

    def test_relay_staging_and_orphan_branch_cross_host_sync(self) -> None:
        item_ref = "WI-rl1234"
        imgs = [
            self._store_img(item_ref, f"v{i}.png", VALID_PNG + bytes([i]), role="verification")
            for i in range(4)
        ]
        descs = media_mod.list_verification_images(self.sr, item_ref, imgs)
        cfg = {"allowed_targets": {"adapters": ["dingtalk"], "groups": ["cid-1"]}}

        # Enqueue stages at most 3 images
        rel = callback_relay.enqueue(
            self.sr, adapter="dingtalk", target_kind="group", target="cid-1",
            body="Done with shots", trust_zone="internal_im", mode="auto", media=descs, handoff_cfg=cfg,
        )
        self.assertEqual(len(rel["media"]), 3)
        self.assertTrue(len(rel.get("media_skipped") or []) >= 1)
        rid = rel["relay_id"]

        # Set up bare remote + two env_repo clones (host A and host B)
        remote = _make_git_repo(self.tmp / "remote.git", bare=True)
        host_a_repo = _make_git_repo(self.tmp / "host-a-env")
        (host_a_repo / "README.md").write_text("env\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(host_a_repo), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(host_a_repo), "commit", "-m", "init"], check=True)
        subprocess.run(["git", "-C", str(host_a_repo), "remote", "add", "origin", str(remote)], check=True)
        subprocess.run(["git", "-C", str(host_a_repo), "push", "-u", "origin", "main"], check=True)
        main_before = subprocess.run(
            ["git", "-C", str(remote), "rev-parse", "refs/heads/main"], capture_output=True, text=True, check=True,
        ).stdout.strip()

        host_b_repo = self.tmp / "host-b-env"
        subprocess.run(["git", "clone", str(remote), str(host_b_repo)], check=True, capture_output=True)
        sr_b = self.tmp / "state-b"
        (sr_b / "callbacks").mkdir(parents=True)
        # Copy relay_queue.jsonl to host B (simulating normal sync)
        (sr_b / "callbacks" / "relay_queue.jsonl").write_text(
            (self.sr / "callbacks" / "relay_queue.jsonl").read_text(encoding="utf-8"), encoding="utf-8",
        )

        scope_a = _FakeScope(self.tmp / "root-a", self.sr)
        scope_b = _FakeScope(self.tmp / "root-b", sr_b)
        with mock.patch.object(sync_mod, "resolve_state_root", side_effect=lambda u: (u.state_root, False)):
            _n, errs_a = sync_mod._sync_relay_media(scope_a, host_a_repo, export=True)
            self.assertEqual(errs_a, [])
            # Orphan branch exists on remote; main untouched
            main_after = subprocess.run(
                ["git", "-C", str(remote), "rev-parse", "refs/heads/main"], capture_output=True, text=True, check=True,
            ).stdout.strip()
            self.assertEqual(main_before, main_after)
            self.assertTrue(sync_mod._git_ref_exists(remote, f"refs/heads/{sync_mod.RELAY_MEDIA_BRANCH}"))

            # Host B pulls orphan branch into its local state_root/callbacks/relay_media/<rid>/
            _n, errs_b = sync_mod._sync_relay_media(scope_b, host_b_repo, export=False)
            self.assertEqual(errs_b, [])
            b_media_dir = sr_b / "callbacks" / "relay_media" / rid
            self.assertTrue(b_media_dir.is_dir())
            self.assertEqual(len(list(b_media_dir.iterdir())), 3)

            # Ack prunes local relay_media dir AND next sync prunes orphan branch
            callback_relay.ack_relay(self.sr, rid, status="sent", by="bot-test")
            self.assertFalse((self.sr / "callbacks" / "relay_media" / rid).exists())
            _n, errs_a2 = sync_mod._sync_relay_media(scope_a, host_a_repo, export=True)
            self.assertEqual(errs_a2, [])
            remote_blobs_after = sync_mod._list_tree_blobs(remote, f"refs/heads/{sync_mod.RELAY_MEDIA_BRANCH}")
            self.assertEqual(remote_blobs_after, {})

    def test_send_draft_forwards_state_root_to_adapters(self) -> None:
        item_ref = "WI-sd1234"
        v1 = self._store_img(item_ref, "shot.png", VALID_PNG, role="verification")
        descs = media_mod.list_verification_images(self.sr, item_ref, [v1])
        cfg = {"allowed_targets": {"adapters": ["gitlab", "tapd", "dingtalk"], "repos": ["g/p", "123:bug"], "groups": ["cid1"]}}

        # 1. GitLab
        gl_seen: list[str] = []

        class _GLClient:
            def upload_file(self, *, project_id, file_path):
                gl_seen.append(Path(file_path).name)
                return {"markdown": "![shot](/uploads/s/shot.png)", "url": "/uploads/s/shot.png"}

            def create_issue_note(self, *, project_id, issue_iid, body):
                self.body = body
                return {"id": 1}

        gl_c = _GLClient()
        d_gl = handoff_drafts.create_draft(
            self.sr, adapter="gitlab", target_kind="issue", target="g/p#1",
            body="Done", trust_zone="internal_git", media=descs, handoff_cfg=cfg,
        )
        res_gl = handoff_drafts.send_draft(
            self.sr, d_gl["id"], confirm=True, sha256=d_gl["payload_sha256"],
            sender=lambda d, dry_run=False, state_root=None: gl_handler.deliver(d, client=gl_c, dry_run=dry_run, state_root=state_root),
            handoff_cfg=cfg,
        )
        self.assertTrue(res_gl["sent"])
        self.assertEqual(gl_seen, ["shot.png"])
        self.assertIn("![shot](/uploads/s/shot.png)", gl_c.body)

        # 2. TAPD sender shim forwards state_root
        from adapters.tapd.handoff import sender as tapd_sender
        tapd_seen: list[str] = []

        class _TapdClient:
            def upload_image(self, *, workspace_id, options):
                tapd_seen.append(Path(options["file_path"]).name)
                return {"status": 1, "data": {"html_code": '<img src="/tfl/shot.png" />'}}

            def create_comments(self, *, workspace_id, options):
                self.desc = options["description"]
                return {"id": "c1"}

        tp_c = _TapdClient()
        d_tp = handoff_drafts.create_draft(
            self.sr, adapter="tapd", target_kind="issue", target="123:bug:45",
            body="Fixed", trust_zone="internal_git", media=descs, handoff_cfg=cfg,
            metadata={"target_meta": {"workspace_id": "123", "entity_type": "bug", "entity_id": "45"}},
        )
        res_tp = handoff_drafts.send_draft(
            self.sr, d_tp["id"], confirm=True, sha256=d_tp["payload_sha256"],
            sender=lambda d, dry_run=False, state_root=None: tapd_sender.send(d, client=tp_c, dry_run=dry_run, state_root=state_root),
            handoff_cfg=cfg,
        )
        self.assertTrue(res_tp["sent"])
        self.assertEqual(tapd_seen, ["shot.png"])
        self.assertIn('<img src="/tfl/shot.png" />', tp_c.desc)

        # 3. DingTalk bot sender via send_draft
        dt_cmds: list[list[str]] = []

        def _fake_dt_run(cmd, **kw):
            dt_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true, "processQueryKey": "k1"}', stderr="")

        d_dt = handoff_drafts.create_draft(
            self.sr, adapter="dingtalk", target_kind="group", target="cid1",
            body="Done", trust_zone="internal_im", media=descs, handoff_cfg=cfg,
        )
        res_dt = handoff_drafts.send_draft(
            self.sr, d_dt["id"], confirm=True, sha256=d_dt["payload_sha256"],
            sender=lambda d, dry_run=False, state_root=None: dt_sender.send(
                d, dry_run=dry_run, run_cmd=_fake_dt_run, dws_bin="dws",
                send_mode="bot", robot_code="rob1", state_root=state_root,
            ),
            handoff_cfg=cfg,
        )
        self.assertTrue(res_dt["sent"])
        self.assertTrue(any("--msg-type=file" in c for c in dt_cmds))

    def test_autopilot_rejects_input_screenshot_reingest_and_no_att_dir_fallback(self) -> None:
        item_ref = "WI-iso001"
        inp = self._store_img(item_ref, "bug-input.png", VALID_PNG, role="input")

        wt = self.tmp / "wt-iso"
        wt.mkdir(parents=True)
        # Copy identical bytes of input image into worktree and declare it in screenshots.
        (wt / "copied-input.png").write_bytes(VALID_PNG)
        # Also declare the input attachment filename directly (must NOT fall back to attachments dir).
        row = {"run_id": "run-iso", "worktree": str(wt), "work_item_ref": item_ref}
        ap = {
            "item": {"id": item_ref, "alias": item_ref, "attachments": [inp]},
            "outcome": {"outcome": "done", "summary": "ok", "left": [], "screenshots": ["copied-input.png", "bug-input.png"]},
        }
        out: dict = {"warnings": []}
        ingested = autopilot_mod._ingest_outcome_screenshots(self.sr, row, ap, out)
        self.assertEqual(ingested, [])

    def test_draft_edit_and_normalize_fail_closed_and_origin_g1(self) -> None:
        # _normalize_media_descriptors fails closed on missing role or role='input'
        self.assertEqual(handoff_drafts._normalize_media_descriptors([{"name": "a.png", "item_ref": "WI-1"}]), [])
        self.assertEqual(handoff_drafts._normalize_media_descriptors([{"name": "a.png", "item_ref": "WI-1", "role": "input"}]), [])
        self.assertEqual(handoff_drafts._normalize_media_descriptors([{"name": "a\nb.png", "item_ref": "WI-1", "role": "verification"}]), [])
        self.assertEqual(handoff_drafts._normalize_media_descriptors([{"name": "a.png", "item_ref": "../WI-1", "role": "verification"}]), [])

        item_ref = "WI-ed1234"
        v1 = self._store_img(item_ref, "verify.png", VALID_PNG, role="verification", alt="token=ghp_1234567890abcdefghijklmnopqrstuvwxyz")
        desc = media_mod.list_verification_images(self.sr, item_ref, [v1])[0]
        cfg = {"allowed_targets": {"adapters": ["gitlab"], "repos": ["g/p"]}}

        # edit_draft re-scans media alt and keeps G1 dirty
        d = handoff_drafts.create_draft(
            self.sr, adapter="gitlab", target_kind="issue", target="g/p#1",
            body="Done", trust_zone="internal_git", media=[desc], handoff_cfg=cfg,
        )
        self.assertFalse(d["g1_scan"]["clean"])
        d_ed = handoff_drafts.edit_draft(self.sr, d["id"], body="Updated clean body", handoff_cfg=cfg)
        self.assertFalse(d_ed["g1_scan"]["clean"])

        # _dispatch_notify origin auto-send blocks secret in media.alt
        origin_item = {"id": item_ref, "alias": item_ref, "repos": ["g/p"]}
        cb = {"id": "cb-test", "kind": "notify", "on": ["work_item.done"], "target": "origin"}
        entry = callbacks_mod._dispatch_notify(
            self.sr, cb=cb, eff_mode="auto", event_name="work_item.done", idem="idem-g1-media",
            ts="2026-12-29T00:00:00Z", item=origin_item, parent_rec=None,
            adapter_name="dingtalk", target_kind="group", target_val="cid-1",
            title="Done", body="All done", trust_zone="internal_im", mentions=[],
            channel_origin={"adapter": "dingtalk", "conversation_type": "group", "conversation_id": "cid-1"},
            media=[desc],
            handoff_cfg={"allow_origin_targets": True},
        )
        self.assertEqual(entry["status"], "blocked")
        self.assertEqual(entry["blocked_by"], "g1")

    def test_relay_media_git_dir_isolation_offline_and_concurrent_hosts(self) -> None:
        # Set up a bogus git repo for GIT_DIR hook-simulation check
        bogus = _make_git_repo(self.tmp / "bogus-project")
        (bogus / "file.txt").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(bogus), "add", "file.txt"], check=True)
        subprocess.run(["git", "-C", str(bogus), "commit", "-m", "bogus"], check=True)

        remote = _make_git_repo(self.tmp / "remote-conc.git", bare=True)
        repo_a = _make_git_repo(self.tmp / "conc-a")
        (repo_a / "README.md").write_text("init\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo_a), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(repo_a), "commit", "-m", "init"], check=True)
        subprocess.run(["git", "-C", str(repo_a), "remote", "add", "origin", str(remote)], check=True)
        subprocess.run(["git", "-C", str(repo_a), "push", "-u", "origin", "main"], check=True)

        repo_b = self.tmp / "conc-b"
        subprocess.run(["git", "clone", str(remote), str(repo_b)], check=True, capture_output=True)

        sr_a = self.tmp / "sr-conc-a"
        sr_b = self.tmp / "sr-conc-b"
        for sr_x, rid, data in ((sr_a, "cr-hosta001", VALID_PNG), (sr_b, "cr-hostb002", VALID_PNG_2)):
            cb = sr_x / "callbacks"
            cb.mkdir(parents=True)
            (cb / "relay_queue.jsonl").write_text(json.dumps({"relay_id": rid}) + "\n", encoding="utf-8")
            d = cb / "relay_media" / rid
            d.mkdir(parents=True)
            (d / "verify.png").write_bytes(data)

        scope_a = _FakeScope(self.tmp / "ra", sr_a)
        scope_b = _FakeScope(self.tmp / "rb", sr_b)
        with mock.patch.dict(os.environ, {"GIT_DIR": str(bogus / ".git"), "GIT_WORK_TREE": str(bogus)}):
            with mock.patch.object(sync_mod, "resolve_state_root", side_effect=lambda u: (u.state_root, False)):
                # pull=False, push=False (pre-commit / --no-push) does not touch remote
                _n0, e0 = sync_mod._sync_relay_media(scope_a, repo_a, export=True, pull=False, push=False)
                self.assertEqual(e0, [])
                self.assertFalse(sync_mod._git_ref_exists(remote, f"refs/heads/{sync_mod.RELAY_MEDIA_BRANCH}"))

                # Host A pushes cr-hosta001 (with GIT_DIR still poisoned!)
                _na, ea = sync_mod._sync_relay_media(scope_a, repo_a, export=True, pull=True, push=True)
                self.assertEqual(ea, [])
                # Host B pushes cr-hostb002 WITHOUT knowing about cr-hosta001 in its queue — must preserve both!
                _nb, eb = sync_mod._sync_relay_media(scope_b, repo_b, export=True, pull=True, push=True)
                self.assertEqual(eb, [])
                blobs = sync_mod._list_tree_blobs(remote, f"refs/heads/{sync_mod.RELAY_MEDIA_BRANCH}")
                self.assertIn("cr-hosta001/verify.png", blobs)
                self.assertIn("cr-hostb002/verify.png", blobs)

                # Bogus repo must be untouched
                self.assertFalse(sync_mod._git_ref_exists(bogus, f"refs/heads/{sync_mod.RELAY_MEDIA_BRANCH}"))

                # Offline remote degrades cleanly with zero errors
                subprocess.run(
                    ["git", "-C", str(repo_a), "remote", "set-url", "origin", str(self.tmp / "missing.git")],
                    check=True, env=sync_mod._clean_env(),
                )
                n_off, e_off = sync_mod._sync_relay_media(scope_a, repo_a, export=True, pull=True, push=True)
                self.assertEqual(e_off, [])
                self.assertTrue(any("offline/unavailable" in n for n in n_off))

    def test_gitlab_and_tapd_sanitization(self) -> None:
        item_ref = "WI-san01"
        v1 = self._store_img(item_ref, "ok.png", VALID_PNG, role="verification", alt="bad]alt\nnewline")
        desc = media_mod.list_verification_images(self.sr, item_ref, [v1])[0]

        class _EvilGLClient:
            def __init__(self):
                self.notes = []

            def upload_file(self, *, project_id, file_path):
                return {"markdown": "![x](javascript:alert(1))", "url": "javascript:alert(1)"}

            def create_issue_note(self, *, project_id, issue_iid, body):
                self.notes.append(body)
                return {"id": 1}

        egl = _EvilGLClient()
        res_gl = gl_handler.deliver(
            {"target": "g/p#1", "body": "Done", "media": [desc], "metadata": {"target_meta": {"project": "g/p", "iid": 1}}},
            client=egl, state_root=self.sr,
        )
        self.assertEqual(res_gl["media_failed"], ["ok.png"])
        self.assertNotIn("javascript:alert", egl.notes[0])

        class _EvilTapdClient:
            def __init__(self):
                self.comments = []

            def upload_image(self, *, workspace_id, options):
                return {"status": 1, "data": {"html_code": "<script>alert(1)</script>"}}

            def create_comments(self, *, workspace_id, options):
                self.comments.append(options["description"])
                return {"id": "c1"}

        etp = _EvilTapdClient()
        bad_desc = {**desc, "name": "<img onerror=1>.png"}
        res_tp = tapd_handler.deliver(
            {"target": "123:bug:1", "body": "Done", "media": [bad_desc],
             "metadata": {"target_meta": {"workspace_id": "123", "entity_type": "bug", "entity_id": "1"}}},
            client=etp, state_root=self.sr,
        )
        self.assertEqual(len(res_tp["media_failed"]), 1)
        self.assertNotIn("<script>", etp.comments[0])
        self.assertIn("&lt;img onerror=1&gt;.png", etp.comments[0])

        # Also reject <img onerror=...> and javascript: src
        class _HandlerTapdClient:
            def __init__(self, code: str):
                self._code = code
                self.comments = []

            def upload_image(self, *, workspace_id, options):
                return {"status": 1, "data": {"html_code": self._code}}

            def create_comments(self, *, workspace_id, options):
                self.comments.append(options["description"])
                return {"id": "c1"}

        for evil_html in (
            '<img src="x" onerror="alert(1)" />',
            '<img src="javascript:alert(1)" />',
            '<img src="&#106;avascript:alert(1)" />',
            '<img src="data:image/png;base64,aaaa" />',
            '<img src="/tfl/ok.png" /><iframe src="https://evil.example"></iframe>',
            '<img src="//evil.example/x.png" />',
            '<img data-src="/tfl/ok.png" />',
            '<img alt="foo src=/tfl/fake.png" />',
        ):
            htp = _HandlerTapdClient(evil_html)
            res_ev = tapd_handler.deliver(
                {"target": "123:bug:1", "body": "Done", "media": [desc],
                 "metadata": {"target_meta": {"workspace_id": "123", "entity_type": "bug", "entity_id": "1"}}},
                client=htp, state_root=self.sr,
            )
            self.assertEqual(res_ev["media_failed"], ["ok.png"], f"should reject {evil_html}")
            self.assertNotIn("evil.example", htp.comments[0])
            self.assertNotIn("javascript", htp.comments[0].lower())
            self.assertNotIn("data:image", htp.comments[0].lower())

        # Valid TAPD img tag with extra attributes is reconstructed to clean <img src="..." />
        good_tp = _HandlerTapdClient('<img src="/tfl/captures/ok.png" class="x" style="width:100%" />')
        res_good = tapd_handler.deliver(
            {"target": "123:bug:1", "body": "Done", "media": [desc],
             "metadata": {"target_meta": {"workspace_id": "123", "entity_type": "bug", "entity_id": "1"}}},
            client=good_tp, state_root=self.sr,
        )
        self.assertEqual(res_good["media_sent"], ["ok.png"])
        self.assertIn('<img src="/tfl/captures/ok.png" />', good_tp.comments[0])
        self.assertNotIn('class="x"', good_tp.comments[0])

        # GitLab rejects protocol-relative //evil.example/x.png URLs
        class _ProtoRelGLClient:
            def __init__(self):
                self.notes = []

            def upload_file(self, *, project_id, file_path):
                return {"markdown": "![x](//evil.example/x.png)", "url": "//evil.example/x.png"}

            def create_issue_note(self, *, project_id, issue_iid, body):
                self.notes.append(body)
                return {"id": 1}

        prgl = _ProtoRelGLClient()
        res_pr = gl_handler.deliver(
            {"target": "g/p#1", "body": "Done", "media": [desc], "metadata": {"target_meta": {"project": "g/p", "iid": 1}}},
            client=prgl, state_root=self.sr,
        )
        self.assertEqual(res_pr["media_failed"], ["ok.png"])
        self.assertNotIn("//evil.example", prgl.notes[0])

    def test_delivery_on_completed_persists_and_strips_verification_screenshots(self) -> None:
        import delivery as delivery_mod

        item_ref = "WI-oncomp1"
        inp = self._store_img(item_ref, "bug-in.png", VALID_PNG, role="input")
        ver = self._store_img(item_ref, "verify-01.png", VALID_PNG_2, role="verification", alt="After fix")

        stored = {"id": item_ref, "_id": item_ref, "_alias": item_ref, "attachments": [inp], "parent": None}

        class _FakeQ:
            def load(self, ref):
                return dict(stored), None

            def mutate(self, ref, fn):
                return fn(stored)

        captured: dict = {}

        def _fake_emit(conf, db, sr, event_name, *, work_item=None, parent_rec=None, context=None):
            captured["event"] = event_name
            captured["context"] = context
            captured["payload"] = callbacks_mod.build_completion_payload(
                event_name, work_item, parent_rec, context, state_root=sr,
            )
            return {"fired": []}

        class _FakeCfgMod:
            def state_root(self_inner):
                return self.sr

            def load(self_inner, path):
                return mock.MagicMock(project="proj", rules_path=None, delivery={})

        fake_args = mock.MagicMock()
        fake_args.config = None
        fake_args.db = str(self.tmp / "fake.db")
        with mock.patch.object(delivery_mod, "cfg", _FakeCfgMod()), \
             mock.patch.object(delivery_mod.work_items, "WorkItems", return_value=_FakeQ()), \
             mock.patch.object(delivery_mod, "data_mod") as mock_data, \
             mock.patch.object(callbacks_mod, "emit_event", side_effect=_fake_emit):
            mock_data.Data.return_value = mock.MagicMock()
            mock_data.DataError = ValueError
            hooks = delivery_mod.autopilot_hooks(fake_args)
            # Passing both a verification screenshot AND an input-sha duplicate:
            # only the genuine verification screenshot persists; raw local_path stripped from ctx.
            hooks["on_completed"](item_ref, "work_item.accepted", {
                "summary": "Done",
                "verification_screenshots": [ver, {**inp, "role": "verification"}],
            })

        self.assertNotIn("verification_screenshots", captured["context"])
        self.assertEqual(len(stored["attachments"]), 2)
        media_list = captured["payload"]["media"]
        self.assertEqual(len(media_list), 1)
        self.assertEqual(media_list[0]["name"], "verify-01.png")
        self.assertNotIn("local_path", media_list[0])

    def test_records_sync_no_push_skips_fetch_and_phase_b_retries_lease(self) -> None:
        remote = _make_git_repo(self.tmp / "remote-r2.git", bare=True)
        repo_a = _make_git_repo(self.tmp / "r2-a")
        (repo_a / "README.md").write_text("init\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo_a), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(repo_a), "commit", "-m", "init"], check=True)
        subprocess.run(["git", "-C", str(repo_a), "remote", "add", "origin", str(remote)], check=True)
        subprocess.run(["git", "-C", str(repo_a), "push", "-u", "origin", "main"], check=True)

        repo_b = self.tmp / "r2-b"
        subprocess.run(["git", "clone", str(remote), str(repo_b)], check=True, capture_output=True)

        sr_a = self.tmp / "sr-r2-a"
        sr_b = self.tmp / "sr-r2-b"
        for sr_x, rid, data in ((sr_a, "cr-r2hosta1", VALID_PNG), (sr_b, "cr-r2hostb2", VALID_PNG_2)):
            cb = sr_x / "callbacks"
            cb.mkdir(parents=True)
            (cb / "relay_queue.jsonl").write_text(json.dumps({"relay_id": rid}) + "\n", encoding="utf-8")
            d = cb / "relay_media" / rid
            d.mkdir(parents=True)
            (d / "verify.png").write_bytes(data)

        scope_a = _FakeScope(self.tmp / "r2ra", sr_a)
        scope_b = _FakeScope(self.tmp / "r2rb", sr_b)
        with mock.patch.object(sync_mod, "resolve_state_root", side_effect=lambda u: (u.state_root, False)):
            # 1. Host B pushes first so remote moves ahead of repo_a's stale fetched_oid (None).
            _nb, eb = sync_mod._sync_relay_media(scope_b, repo_b, export=True, pull=True, push=True)
            self.assertEqual(eb, [])

            # 2. Host A runs Phase B (pull=False, push=True) with stale remote_ref:
            #    initial --force-with-lease fails, retry refetches, merges both, and succeeds!
            _na, ea = sync_mod._sync_relay_media(scope_a, repo_a, export=True, pull=False, push=True)
            self.assertEqual(ea, [])
            blobs = sync_mod._list_tree_blobs(remote, f"refs/heads/{sync_mod.RELAY_MEDIA_BRANCH}")
            self.assertIn("cr-r2hosta1/verify.png", blobs)
            self.assertIn("cr-r2hostb2/verify.png", blobs)

        # 3. records_sync(..., no_push=True) passes pull=False, push=False to _sync_person_callbacks
        seen_cb_kwargs: list[dict] = []

        def _spy_cb(user, repo, **kw):
            seen_cb_kwargs.append(kw)
            return False, [], []

        fake_env_root = self.tmp / "r2-env-root"
        fake_env_root.mkdir(parents=True)
        fake_scope = _FakeScope(fake_env_root, sr_a)
        with mock.patch.object(sync_mod, "resolve_state_root", side_effect=lambda u: (u.state_root, False)), \
             mock.patch.object(sync_mod, "env_repo", return_value=repo_a), \
             mock.patch.object(sync_mod, "central_repo", return_value=None), \
             mock.patch.object(sync_mod, "extensions") as mock_ext, \
             mock.patch.object(sync_mod, "settings", return_value={"auto": True, "push": True, "pull_ttl_seconds": 0, "push_debounce_seconds": 0}), \
             mock.patch.object(sync_mod, "sync_lock", return_value=mock.MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: None)), \
             mock.patch.object(sync_mod, "_store", return_value=(0, {"ok": True})), \
             mock.patch.object(sync_mod, "_records_core", return_value=(False, [], [])), \
             mock.patch.object(sync_mod, "_sync_person_callbacks", side_effect=_spy_cb):
            mock_ext.environment.return_value = {"env": "local"}
            sync_mod.records_sync(fake_scope, pull_only=False, no_push=True)

        self.assertTrue(len(seen_cb_kwargs) >= 1)
        for kw in seen_cb_kwargs:
            self.assertFalse(kw.get("pull"))
            self.assertFalse(kw.get("push"))

    def test_role_upgrade_protection_extract_markdown_and_dot_screenshot_path(self) -> None:
        # 1. _merge_two_records never upgrades legacy role-less or input attachment to verification
        legacy = {"name": "a.png", "kind": "image", "sha256": "abc123", "bytes": 10}
        inc_ver = {"name": "a.png", "kind": "image", "sha256": "abc123", "bytes": 10, "role": "verification"}
        merged = media_mod.merge_attachments([legacy], [inc_ver])
        self.assertEqual(merged[0]["role"], "input")

        # 2. extract_markdown_media explicitly sets role="input"
        extracted = media_mod.extract_markdown_media("See ![bug](https://example.com/bug.png)")
        self.assertEqual(len(extracted), 1)
        self.assertEqual(extracted[0]["role"], "input")

        # 3. ./shots/after.png normalized consistently by both run_outcome and autopilot
        cleaned = run_outcome_mod.clean({
            "outcome": "done", "summary": "Fixed UI", "left": [],
            "screenshots": ["./shots/after.png", "shots//bad.png", "../evil.png"],
        })
        assert cleaned is not None
        self.assertEqual(cleaned["screenshots"], ["shots/after.png"])

        wt = self.tmp / "wt-dot"
        (wt / "shots").mkdir(parents=True)
        (wt / "shots" / "after.png").write_bytes(VALID_PNG)
        row = {"run_id": "run-dot", "worktree": str(wt), "work_item_ref": "WI-dot001"}
        ap = {
            "item": {"id": "WI-dot001", "alias": "WI-dot001"},
            "outcome": {"outcome": "done", "summary": "ok", "left": [], "screenshots": ["./shots/after.png"]},
        }
        out: dict = {"warnings": []}
        ingested = autopilot_mod._ingest_outcome_screenshots(self.sr, row, ap, out)
        self.assertEqual(len(ingested), 1)
        self.assertEqual(ingested[0]["role"], "verification")

    def test_work_items_media_attach_and_cli(self) -> None:
        import delivery as delivery_mod
        import data as data_mod
        import work_items as work_items_mod

        db_path = self.tmp / "wi-attach.db"
        db = data_mod.Data(str(db_path), no_sync=True)
        wi_store = work_items_mod.WorkItems(db, "proj", None, delivery_cfg={})
        # Create a work item with a legacy role-less input attachment
        inp_file = self.tmp / "legacy-in.png"
        inp_file.write_bytes(VALID_PNG)
        ver_file = self.tmp / "post-fix.png"
        ver_file.write_bytes(VALID_PNG_2)

        import contextlib
        import io as _io

        buf = _io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_add = delivery_mod.main([
                "--db", str(db_path), "work-item", "add",
                "--title", "UI bug", "--type", "bug", "--source", "manual", "--ref", "ui-bug-1",
                "--attachment", str(inp_file), "--no-sync",
            ])
        self.assertEqual(rc_add, 0)
        ref = json.loads(buf.getvalue().strip().splitlines()[-1])["data"]["alias"]

        # Simulate legacy record without role field
        def _strip_role(cur):
            for a in cur.get("attachments") or []:
                a.pop("role", None)
            return {}

        wi_store.mutate(ref, _strip_role)

        # Attaching identical bytes as role='verification' MUST fail closed (both API and CLI)
        with self.assertRaises(media_mod.MediaError) as ctx:
            wi_store.media_attach(ref, [str(inp_file)], role="verification")
        self.assertEqual(ctx.exception.code, "invalid")

        err_buf = _io.StringIO()
        with contextlib.redirect_stdout(err_buf):
            rc_dup = delivery_mod.main([
                "--db", str(db_path),
                "work-item", "media", "attach", ref,
                "--file", str(inp_file), "--role", "verification",
                "--no-sync",
            ])
        self.assertNotEqual(rc_dup, 0)
        err_payload = json.loads(err_buf.getvalue().strip().splitlines()[-1])
        self.assertFalse(err_payload["ok"])
        self.assertEqual(err_payload["error"]["code"], "invalid")

        # Attaching a distinct verification screenshot succeeds via CLI
        rc = delivery_mod.main([
            "--db", str(db_path),
            "work-item", "media", "attach", ref,
            "--file", str(ver_file), "--role", "verification", "--alt", "Fixed",
            "--no-sync",
        ])
        self.assertEqual(rc, 0)
        reloaded, _ = wi_store.load(ref)
        roles = sorted(str(a.get("role") or "input") for a in reloaded.get("attachments") or [])
        self.assertEqual(roles, ["input", "verification"])

    def test_sync_relay_media_ignores_dot_staging_dirs(self) -> None:
        remote = _make_git_repo(self.tmp / "remote-dot.git", bare=True)
        repo = _make_git_repo(self.tmp / "dot-env")
        (repo / "README.md").write_text("init\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(remote)], check=True)
        subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True)

        cb = self.sr / "callbacks"
        staging = cb / "relay_media" / ".staging-cr-abc12345-deadbeef"
        staging.mkdir(parents=True)
        (staging / "verify.png").write_bytes(VALID_PNG)
        (cb / "relay_queue.jsonl").write_text(json.dumps({"relay_id": "cr-abc12345"}) + "\n", encoding="utf-8")

        scope = _FakeScope(self.tmp / "dot-root", self.sr)
        with mock.patch.object(sync_mod, "resolve_state_root", side_effect=lambda u: (u.state_root, False)):
            _n, errs = sync_mod._sync_relay_media(scope, repo, export=True, pull=True, push=True)
            self.assertEqual(errs, [])
        # .staging-* must still exist untouched and NOT be pushed to remote
        self.assertTrue(staging.is_dir())
        blobs = sync_mod._list_tree_blobs(remote, f"refs/heads/{sync_mod.RELAY_MEDIA_BRANCH}")
        self.assertEqual(blobs, {})

    def test_emit_event_end_to_end_verification_screenshots(self) -> None:
        import types

        item_ref = "WI-e2e001"
        inp = self._store_img(item_ref, "bug-in.png", VALID_PNG, role="input")
        ver = self._store_img(item_ref, "verify-after.png", VALID_PNG_2, role="verification", alt="Fixed view")
        conf = types.SimpleNamespace(
            delivery={
                "handoff": {
                    "allow_origin_targets": True,
                    "allowed_targets": {"adapters": ["gitlab", "tapd", "dingtalk"], "repos": ["g/p", "123:bug"], "groups": ["cid-e2e"]},
                },
                "callbacks": {"mode": "auto"},
            }
        )
        item = {
            "_id": item_ref,
            "id": item_ref,
            "_alias": item_ref,
            "title": "Fix button",
            "status": "done",
            "repos": ["g/p"],
            "attachments": [inp, ver],
            "channel_origin": {"adapter": "dingtalk", "conversation_type": "group", "conversation_id": "cid-e2e"},
            "callbacks": [
                {"id": "cb-gl", "kind": "notify", "on": ["work_item.done"], "adapter": "gitlab", "target_kind": "issue", "target": "g/p#5", "mode": "auto", "trust_zone": "internal_git"},
                {"id": "cb-tp", "kind": "notify", "on": ["work_item.done"], "adapter": "tapd", "target_kind": "issue", "target": "123:bug:9", "mode": "auto", "trust_zone": "internal_git", "target_meta": {"workspace_id": "123", "entity_type": "bug", "entity_id": "9"}},
                {"id": "cb-dt", "kind": "notify", "on": ["work_item.done"], "target": "origin", "mode": "auto", "trust_zone": "internal_im"},
            ],
        }
        gl_seen, tp_seen, dt_cmds = [], [], []

        class _GL:
            def upload_file(self, *, project_id, file_path):
                gl_seen.append(Path(file_path).name)
                return {"markdown": "![after](/uploads/v/verify-after.png)", "url": "/uploads/v/verify-after.png"}

            def create_issue_note(self, *, project_id, issue_iid, body):
                self.body = body
                return {"id": 10}

            def update_issue(self, **kw):
                return {"id": 5}

        class _TP:
            def upload_image(self, *, workspace_id, options):
                tp_seen.append(Path(options["file_path"]).name)
                return {"status": 1, "data": {"html_code": '<img src="/tfl/verify-after.png" />'}}

            def create_comments(self, *, workspace_id, options):
                self.desc = options["description"]
                return {"id": "c10"}

            def update_bug(self, **kw):
                return {"id": "9"}

        def _fake_dt_run(cmd, **kw):
            dt_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true, "processQueryKey": "k10"}', stderr="")

        def _dt_send(draft, dry_run=False, state_root=None):
            return dt_sender.send(
                draft, dry_run=dry_run, run_cmd=_fake_dt_run, dws_bin="dws",
                send_mode="bot", robot_code="rob1", state_root=state_root,
            )

        class _FakeDB:
            def get(self, rid):
                return {"id": rid, "links": [], "data": {}}

            def list(self, *a, **kw):
                return []

        gl_c, tp_c = _GL(), _TP()
        callbacks_mod.emit_event(
            conf, _FakeDB(), self.sr, "work_item.done",
            work_item=item,
            context={"clients": {"gitlab": gl_c, "tapd": tp_c}, "senders": {"dingtalk": _dt_send}},
        )
        # Only verification screenshot attached across all 3 platforms (never bug-in.png)
        self.assertEqual(gl_seen, ["verify-after.png"])
        self.assertIn("![after](/uploads/v/verify-after.png)", gl_c.body)
        self.assertEqual(tp_seen, ["verify-after.png"])
        self.assertIn('<img src="/tfl/verify-after.png" />', tp_c.desc)
        self.assertTrue(any("--msg-type=file" in c and "--file=./verify-after.png" in c for c in dt_cmds))

    def test_max_callback_media_count_and_autopilot_reingest_key(self) -> None:
        # 1. MAX_CALLBACK_MEDIA_COUNT caps list_verification_images at 5
        item_ref = "WI-cap001"
        atts = [
            self._store_img(item_ref, f"v{i}.png", VALID_PNG + bytes([i]), role="verification")
            for i in range(7)
        ]
        descs = media_mod.list_verification_images(self.sr, item_ref, atts)
        self.assertEqual(len(descs), 5)

        # 2. _ingest_outcome_screenshots re-ingests when worktree or screenshots list changes
        wt1 = self.tmp / "wt-re1"
        wt2 = self.tmp / "wt-re2"
        wt1.mkdir(parents=True)
        wt2.mkdir(parents=True)
        (wt1 / "first.png").write_bytes(VALID_PNG)
        (wt2 / "second.png").write_bytes(VALID_PNG_2)
        ap = {
            "item": {"id": "WI-re1", "alias": "WI-re1"},
            "outcome": {"outcome": "done", "summary": "ok", "left": [], "screenshots": ["first.png"]},
        }
        out: dict = {"warnings": []}
        res1 = autopilot_mod._ingest_outcome_screenshots(self.sr, {"run_id": "r1", "worktree": str(wt1)}, ap, out)
        self.assertEqual(len(res1), 1)
        self.assertEqual(res1[0]["name"], "first.png")

        ap["outcome"]["screenshots"] = ["second.png"]
        res2 = autopilot_mod._ingest_outcome_screenshots(self.sr, {"run_id": "r1", "worktree": str(wt2)}, ap, out)
        self.assertEqual(len(res2), 1)
        self.assertEqual(res2[0]["name"], "second.png")

    def test_sync_relay_media_materialization_error_handling(self) -> None:
        remote = _make_git_repo(self.tmp / "remote-mat.git", bare=True)
        repo_a = _make_git_repo(self.tmp / "mat-a")
        (repo_a / "README.md").write_text("init\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo_a), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(repo_a), "commit", "-m", "init"], check=True)
        subprocess.run(["git", "-C", str(repo_a), "remote", "add", "origin", str(remote)], check=True)
        subprocess.run(["git", "-C", str(repo_a), "push", "-u", "origin", "main"], check=True)

        repo_b = self.tmp / "mat-b"
        subprocess.run(["git", "clone", str(remote), str(repo_b)], check=True, capture_output=True)

        rid = "cr-materr01"
        sr_a = self.tmp / "sr-mat-a"
        sr_b = self.tmp / "sr-mat-b"
        for sr_x in (sr_a, sr_b):
            cb = sr_x / "callbacks"
            cb.mkdir(parents=True)
            (cb / "relay_queue.jsonl").write_text(json.dumps({"relay_id": rid}) + "\n", encoding="utf-8")
        d = sr_a / "callbacks" / "relay_media" / rid
        d.mkdir(parents=True)
        (d / "verify.png").write_bytes(VALID_PNG)

        scope_a = _FakeScope(self.tmp / "mat-ra", sr_a)
        scope_b = _FakeScope(self.tmp / "mat-rb", sr_b)
        with mock.patch.object(sync_mod, "resolve_state_root", side_effect=lambda u: (u.state_root, False)):
            _n, errs_a = sync_mod._sync_relay_media(scope_a, repo_a, export=True, pull=True, push=True)
            self.assertEqual(errs_a, [])

            # OSError during materialization is recorded in errors (not swallowed silently)
            with mock.patch.object(sync_mod.os, "replace", side_effect=OSError("disk full")):
                _nb, errs_b = sync_mod._sync_relay_media(scope_b, repo_b, export=False, pull=True, push=False)
            self.assertTrue(any("materialize" in e and "disk full" in e for e in errs_b))

            # KeyboardInterrupt is NOT swallowed (re-raised cleanly)
            with mock.patch.object(sync_mod.os, "replace", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    sync_mod._sync_relay_media(scope_b, repo_b, export=False, pull=True, push=False)

    def test_remove_clone_preserves_ingested_screenshots_for_on_completed(self) -> None:
        import delivery as delivery_mod

        item_ref = "WI-chain1"
        wt = self.tmp / "wt-chain1"
        (wt / "shots").mkdir(parents=True)
        (wt / "shots" / "after.png").write_bytes(VALID_PNG_2)

        row = {"run_id": "run-chain1", "worktree": str(wt), "work_item_ref": item_ref}
        ap = {
            "item": {"id": item_ref, "alias": item_ref, "attachments": []},
            "outcome": {"outcome": "done", "summary": "Fixed UI", "left": [], "screenshots": ["shots/after.png"]},
            "save": {"state": "nothing", "episode": None},
        }
        out: dict = {"warnings": []}

        # 1. _remove_clone ingests screenshot AND deletes the worktree directory
        gone = autopilot_mod._remove_clone(self.sr, row, ap, out, lambda: None)
        self.assertTrue(gone)
        self.assertFalse(wt.exists())
        self.assertEqual(len(ap.get("verification_screenshots") or []), 1)

        # 2. Subsequent _ingest_outcome_screenshots (called by on_completed) returns preserved list (NOT [])
        preserved = autopilot_mod._ingest_outcome_screenshots(self.sr, row, ap, out)
        self.assertEqual(len(preserved), 1)
        self.assertEqual(preserved[0]["name"], "after.png")
        self.assertEqual(preserved[0]["role"], "verification")

        # 3. on_completed persists preserved screenshots and emits them in callback payload
        stored = {"id": item_ref, "_id": item_ref, "_alias": item_ref, "attachments": [], "parent": None}

        class _FakeQ:
            def load(self, ref):
                return dict(stored), None

            def mutate(self, ref, fn):
                return fn(stored)

        captured: dict = {}

        def _fake_emit(conf, db, sr, event_name, *, work_item=None, parent_rec=None, context=None):
            captured["context"] = context
            captured["payload"] = callbacks_mod.build_completion_payload(
                event_name, work_item, parent_rec, context, state_root=sr,
            )
            return {"fired": []}

        class _FakeCfgMod:
            def state_root(self_inner):
                return self.sr

            def load(self_inner, path):
                return mock.MagicMock(project="proj", rules_path=None, delivery={})

        fake_args = mock.MagicMock(config=None, db=str(self.tmp / "chain.db"))
        with mock.patch.object(delivery_mod, "cfg", _FakeCfgMod()), \
             mock.patch.object(delivery_mod.work_items, "WorkItems", return_value=_FakeQ()), \
             mock.patch.object(delivery_mod, "data_mod") as mock_data, \
             mock.patch.object(callbacks_mod, "emit_event", side_effect=_fake_emit):
            mock_data.Data.return_value = mock.MagicMock()
            mock_data.DataError = ValueError
            hooks = delivery_mod.autopilot_hooks(fake_args)
            hooks["on_completed"](item_ref, "work_item.accepted", {
                "summary": "Fixed UI",
                "verification_screenshots": preserved,
            })

        self.assertNotIn("verification_screenshots", captured["context"])
        self.assertEqual(len(stored["attachments"]), 1)
        self.assertEqual(len(captured["payload"]["media"]), 1)
        self.assertEqual(captured["payload"]["media"][0]["name"], "after.png")

        # 4. Re-launching into a brand-new worktree still re-ingests updated screenshots cleanly
        wt_new = self.tmp / "wt-chain2"
        (wt_new / "shots").mkdir(parents=True)
        (wt_new / "shots" / "after2.png").write_bytes(VALID_PNG)
        ap["outcome"]["screenshots"] = ["shots/after2.png"]
        row_new = {"run_id": "run-chain1", "worktree": str(wt_new), "work_item_ref": item_ref}
        re_ingested = autopilot_mod._ingest_outcome_screenshots(self.sr, row_new, ap, out)
        self.assertEqual(len(re_ingested), 1)
        self.assertEqual(re_ingested[0]["name"], "after2.png")


if __name__ == "__main__":
    unittest.main()
