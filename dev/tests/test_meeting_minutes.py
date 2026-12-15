"""[IN-408af911.AC3] Offline contracts for the personal meeting reader. Never invoke a real DWS."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from adapters.dingtalk.meeting import minutes  # noqa: E402

DOC = "https://alidocs.dingtalk.com/i/nodes/doc-01"
MIN = "https://shanji.dingtalk.com/app/transcribes/m-01"
TRANSCRIPT = dict(taskUuid="m-01", direction="0", complete=True, pages=1,
                  paragraphCount=2, duplicateCount=0,
                  paragraphList=[{"text": "开会。"}, {"sentences": [{"sentence": "周五"}, {"text": "发版。"}]}])
RESULT = dict(scope="mine", count=1, scannedCount=1, complete=True, pages=1,
              minutes=[dict(title="研发周会", taskUuid="m-01")])


def envelope(data):
    count = data.get("count", data.get("paragraphCount"))
    return dict(ok=True, outcome="success", data=data, meta=dict(count=count,
                pagination=dict(endpoint_exhausted=True, pages=1, items=count)))


def done(data):
    return subprocess.CompletedProcess([], 0, stdout=json.dumps(data).encode())


class MeetingReader(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HOME=home, CODEX_HOME=str(Path(home) / ".codex")))
        self.confirm = Mock(return_value=True)
        self.clean_input = Mock(side_effect=lambda text: text.replace("\u200b", ""))
        self.clean_output = Mock(side_effect=lambda text: text)
        self.message = dict(user_text=True, staff_id="owner", sender_corp_id="c", chatbot_corp_id="c", conversation_id="room",
                            message_id="m", conversation_type="1", text="总结最新听记")
        self.config = dict(owner="owner", corp_id="c", groups={"room": {"project": "x"}})
        self.run = self.enterContext(patch.object(minutes.subprocess, "run", return_value=done(envelope(TRANSCRIPT))))

    def read(self, query="最新听记", source="minutes", **fields):
        return minutes.read_source("/bin/mock-dws", {**self.message, **fields}, self.config, source, query,
                                   clean_input=self.clean_input, clean_output=self.clean_output, confirm=self.confirm)

    def test_latest_only_explicit_and_all_paragraphs(self):
        self.assertEqual(self.read(text="请整理我最新听记"), "开会。\n周五发版。")
        argv = self.run.call_args.args[0]
        self.assertEqual(argv[:3], ["/bin/mock-dws", "minutes", "+transcript"])
        self.assertNotIn("--id", argv)
        self.assertIn("--page-limit", argv)

    def test_owner_or_exact_enabled_mentioned_group(self):
        self.message.update(conversation_type="2", bot_mentioned=True)
        self.read()
        with self.assertRaises(ValueError):
            self.read(staff_id="member")
        self.config["groups"]["room"]["allow_meeting_lookup"] = True
        self.read(staff_id="member")
        self.assertEqual(self.run.call_count, 2)
        self.run.reset_mock()
        for fields in [dict(user_text=False), dict(user_text=1), dict(bot_mentioned=1), dict(bot_mentioned=False), dict(conversation_id="other"),
                       dict(staff_id="member", conversation_type="1"), dict(sender_corp_id="foreign"),
                       dict(sender_corp_id="foreign", chatbot_corp_id="foreign"), dict(message_id=""),
                       dict(staff_id=""), dict(conversation_type="3")]:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.read(**fields)
        for flag in [None, "true", 1, False]:
            self.config["groups"]["room"]["allow_meeting_lookup"] = flag
            with self.assertRaises(ValueError):
                self.read(staff_id="member")
        self.run.assert_not_called()

    def test_literal_links(self):
        for link in [MIN, MIN + "?from=share", "https://shanji.dingtalk.com/meeting/minutes?taskUuid=m-01"]:
            self.read(link, text="请总结听记：" + link + "。")
            argv = self.run.call_args.args[0]
            self.assertEqual(argv[argv.index("--id") + 1], "m-01")
        self.run.return_value = done({"markdown": "开会\n周五发版", "success": True})
        query = DOC + "?utm_scene=team"
        self.assertEqual(self.read(query, "document", text="总结文档：" + query), "开会\n周五发版")
        self.assertEqual(self.run.call_args.args[0][1:], ["doc", "read", "--node", "doc-01",
                                                        "--content-format", "markdown", "--format", "json"])

    def test_reject_unbound_or_unsafe_targets_before_dws(self):
        for query, source, text in [("latest", "minutes", "帮我总结"), ("最新听记", "minutes", "最新听记、最新听记"),
                                    ("最新听记", "minutes", "听记《最新听记》"),
                                    ("最新听记", "minutes", "最新听记 和 " + DOC),
                                    ("研发周会", "minutes", "听记《研发周会》《产品周会》"),
                                    ("研发周会", "minutes", "听记《研发周会》和最新听记"),
                                    ("研发周会", "minutes", "总结听记：研发周会"),
                                    ("研发周会", "minutes", "听记《研发周会》" + DOC),
                                    ("--profile", "minutes", "总结听记《--profile》"),
                                    ("研发", "minutes", "听记《研发周会》"), ("周会", "minutes", "总结周会"),
                                    ("latest", "minutes", "总结最新听记"), ("m-01", "minutes", MIN),
                                    (MIN, "minutes", MIN + "2"), (DOC, "document", DOC + " " + MIN),
                                    (DOC, "document", "请读 https://example.org/?" + DOC),
                                    (DOC, "document", "上一条"), (DOC, "minutes", DOC), (DOC, "other", DOC)]:
            with self.subTest(query=query, text=text), self.assertRaises(ValueError):
                self.read(query, source, text=text, quote=DOC)
        for link in [DOC.replace("https", "http"), DOC.replace(".com", ".com.evil"), DOC + "?url=https://bad",
                     DOC + "/next", DOC + "#fragment", DOC.replace(".com", ".com@evil"), DOC + "%0a"]:
            with self.subTest(link=link), self.assertRaises(ValueError):
                self.read(link, "document", text=link)
        self.run.assert_not_called()

    def test_title_mine_only(self):
        self.run.side_effect = [done(envelope(RESULT)), done(TRANSCRIPT)]
        self.read("研发周会", text="总结听记《研发周会》")
        search, transcript = [c.args[0] for c in self.run.call_args_list]
        self.assertEqual(search[1:7], ["minutes", "+search", "--query", "研发周会", "--scope", "mine"])
        self.assertIn("--page-all", search)
        self.assertEqual(transcript[transcript.index("--id") + 1], "m-01")

    def test_bad_search_never_opens_transcript(self):
        for fields in [dict(scope="all"), dict(complete=False), dict(scannedCount=2, count=2, minutes=RESULT["minutes"] * 2),
                       dict(minutes=[dict(title="研发周会2", taskUuid="m-01")]),
                       dict(minutes=[dict(title="研发周会", taskUuid="--profile")])]:
            self.run.return_value = done(envelope({**RESULT, **fields}))
            with self.assertRaises(ValueError):
                self.read("研发周会", text="总结听记《研发周会》")
            self.run.assert_called_once()
            self.run.reset_mock()

    def test_invalid_partial_or_wrong_transcript(self):
        for fields in [dict(complete=1), dict(complete=False), dict(nextToken="n"), dict(paragraphCount=1),
                       dict(taskUuid="other"), dict(direction="1"), dict(pages=999),
                       dict(paragraphList=[{"text": "x"}, {}]), dict(paragraphList=["x", "y"])]:
            self.run.return_value = done(envelope({**TRANSCRIPT, **fields}))
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.read(MIN, text=MIN)
        for fields in [dict(outcome="pending"), dict(ok=False), dict(meta={"pagination":{"endpoint_exhausted":False}}),
                       dict(meta={"pagination":{"endpoint_exhausted":True, "next_token":"n"}})]:
            self.run.return_value = done({**envelope(TRANSCRIPT), **fields})
            with self.assertRaises(ValueError):
                self.read()

    def test_bad_document(self):
        for data in [dict(markdown=""), dict(markdown="x", truncated=True), dict(markdown="x", success=False),
                     dict(markdown="x", nodeId="other"), dict(markdown="x" * 200000), dict(markdown=["bad"]),
                     dict(markdown="x", complete=False), dict(text="not markdown")]:
            self.run.return_value = done(data)
            with self.assertRaises(ValueError):
                self.read(DOC, "document", text=DOC)

    def test_document_does_not_pass_external_attachments_or_hidden_characters(self):
        self.run.return_value = done({"markdown": "文\u200b档 [附件](https://example.org/temporary?secret=123)"})
        self.clean_output.side_effect = None
        self.clean_output.return_value = "文档 附件"
        result = self.read(DOC, "document", text=DOC)
        self.clean_output.assert_called_once_with("文档 [附件](https://example.org/temporary?secret=123)")
        self.assertIn("文档", result)
        self.assertNotIn("temporary", result)

    def test_wire_size_limit(self):
        self.run.return_value = done(dict(markdown="small", padding="x" * minutes.MAX_BYTES))
        with self.assertRaises(ValueError):
            self.read(DOC, "document", text=DOC)

    def test_errors_not_echoed(self):
        for failure in [OSError("secret"), subprocess.TimeoutExpired("secret", 1),
                        subprocess.CompletedProcess([], 1, b"secret"), subprocess.CompletedProcess([], 0, b"secret")]:
            self.run.side_effect = [failure]
            with self.assertRaises(ValueError) as raised:
                self.read()
            self.assertNotIn("secret", str(raised.exception))

    def test_confirmation_precedes_any_lookup(self):
        for text, query, source in [("不要总结最新听记", "最新听记", "minutes"),
                                    ("请查其他群的最新听记", "最新听记", "minutes"),
                                    ("听记《研发周会》", "研发周会", "minutes"),
                                    ("总结" + DOC, DOC, "document")]:
            for result in (None, False, 1, "true", {"allow": True}):
                self.confirm.return_value = result
                with self.subTest(text=text, result=result), self.assertRaises(ValueError):
                    self.read(query, source, text=text)
                self.confirm.assert_called_once_with(source, query, text)
                self.confirm.reset_mock()
        self.run.assert_not_called()

    def test_confirmation_errors_fail_closed(self):
        self.confirm.side_effect = RuntimeError("private")
        with self.assertRaises(ValueError) as raised:
            self.read()
        self.assertNotIn("private", str(raised.exception))
        self.run.assert_not_called()

    def test_untrusted_or_unbound_event_never_reaches_confirmation(self):
        for fields in [dict(user_text=False), dict(staff_id="guest"), dict(conversation_type="2"),
                       dict(text="听记《最新听记》"), dict(text="最新听记\u200b"), dict(text="无关内容")]:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.read(**fields)
        self.confirm.assert_not_called()
        self.run.assert_not_called()
