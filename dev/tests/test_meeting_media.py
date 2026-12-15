"""[IN-408af911.AC2] Synthetic DWS responses only. No credentials or network."""
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from adapters.dingtalk.meeting import media


def stamp(seconds):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - seconds))


def recording(mid="old", **fields):
    row = dict(messageId=mid, conversationId="cid", senderId="open-me", sender="Pat",
               createTime=stamp(10), messageType="file",
               resourceRefs=[dict(type="fileId", contentType="file", resourceId="f-" + mid, name="memo.M4A")])
    return dict(row, **fields)


def done(data):
    return subprocess.CompletedProcess([], 0, json.dumps(data))


class TestAudio(unittest.TestCase):
    def setUp(self):
        self.event = dict(staff_id="staff", message_id="now", conversation_id="cid",
                          conversation_type="2", bot_mentioned=True)
        self.current = recording("now", createTime=stamp(1), messageType="text", resourceRefs=[])
        self.rows = [self.current, recording()]
        self.page = dict(messages=self.rows, complete=True, hasMore=False, failedCount=0, failures=[])
        self.downloads = []
        self.mutate = lambda result, path: None
        mock = patch.object(subprocess, "run", side_effect=self.run_cli)
        self.cli = mock.start()
        self.addCleanup(mock.stop)

    def run_cli(self, args, **kwargs):
        value = lambda key: args[args.index(key) + 1]
        self.assertGreater(kwargs["timeout"], 0)
        if "+chat-messages" in args:
            self.assertEqual(value("--conversation-id"), "cid")
            return done(dict(self.page, count=len(self.rows)))
        self.assertIn("+messages-resource-download", args)
        self.assertEqual(value("--open-conversation-id"), "cid")
        mid = value("--message-id")
        self.downloads.append(mid)
        path = Path(kwargs["cwd"]) / value("--output")
        path.write_bytes(b"123")
        self.path = path
        result = dict(resourceId=value("--resource-id"), messageId=mid, messageVerified=True,
                      resourceType=value("--type"), localPath=path.name, sizeBytes=3)
        self.mutate(result, path)
        return done(result)

    def read(self, limit=100):
        with media.history_audio("dws", self.event, limit) as paths:
            self.assertTrue(all(p.read_bytes() == b"123" for p in paths))
            return paths

    def test_adjacent_only_chronological_and_cleanup(self):
        self.rows.extend([recording("older"), recording("stop", senderId="another"), recording("unused")])
        self.page.update(complete=False, hasMore=True, stopReason="single_page")
        paths = self.read()
        self.assertEqual(self.downloads, ["older", "old"])
        self.assertFalse(paths[0].parent.exists())

    def test_quote_overrides_nearer_recordings_only_in_same_group(self):
        self.rows.append(recording("other", senderId="another", messageType="voice",
                                   resourceRefs=[dict(type="mediaId", resourceId="voice")]))
        self.current["quotedMessage"] = dict(messageId="other")
        self.read()
        self.assertEqual(self.downloads, ["other"])
        for quote in [dict(messageId="absent"), dict(messageId="other", conversationId="x"), {}]:
            self.current["quotedMessage"] = quote
            self.assertRaises(ValueError, self.read)
        self.assertEqual(self.downloads, ["other"])

    def test_untrusted_event_never_reads(self):
        for changes in [dict(conversation_type="1"), dict(staff_id=""), dict(message_id=""),
                        dict(bot_mentioned=False), dict(sender_corp_id="A", chatbot_corp_id="B")]:
            with patch.dict(self.event, changes):
                self.assertRaises(ValueError, self.read)
        self.cli.assert_not_called()

    def test_no_display_name_fallback_or_untrusted_resources(self):
        for changes in [dict(senderId="other"), dict(senderId=""), dict(messageType="text"),
                        dict(messageType="image"), dict(conversationId="x"), dict(resourceRefs=[]),
                        dict(createTime=stamp(43201)), dict(createTime=stamp(-120)),
                        dict(forwarded=[{}]), dict(quotedMessage={"messageId":"another"}),
                        dict(resourceRefs=[dict(type="fileId", resourceId="f", name="a.exe")])]:
            self.rows[1] = recording(**changes)
            self.assertRaises(ValueError, self.read)
        self.assertFalse(self.downloads)

    def test_reject_partial_duplicate_missing_and_oversized_batches(self):
        for changes in [dict(partial=True), dict(decryptFailedCount=1), dict(failedCount=1),
                        dict(truncated=True), dict(complete=False), dict(failures=["read"])]:
            with patch.dict(self.page, changes):
                self.assertRaises(ValueError, self.read)
        self.rows.extend(recording(str(i)) for i in range(5))
        self.assertRaises(ValueError, self.read)
        self.rows[:] = [self.current, recording(), self.current]
        self.assertRaises(ValueError, self.read)
        self.rows.pop(0)
        self.rows.pop()
        self.assertRaises(ValueError, self.read)
        self.assertFalse(self.downloads)

    def test_failed_or_unsafe_download_aborts_and_cleans(self):
        for changes in [dict(messageVerified=False), dict(messageId="wrong"), dict(resourceId="wrong"),
                        dict(localPath="../outside"), dict(sizeBytes=500), dict(resourceType="mediaId")]:
            self.mutate = lambda result, path: result.update(changes)
            self.assertRaises(ValueError, self.read)
            self.assertFalse(self.path.parent.exists())
        def symlink(result, path):
            path.unlink()
            path.symlink_to("missing")
        self.mutate = symlink
        self.assertRaises(ValueError, self.read)
        self.mutate = lambda result, path: None
        with patch.object(media, "MAX_FILE_BYTES", 2):
            self.assertRaises(ValueError, self.read)

    def test_timeout_is_value_error(self):
        self.cli.side_effect = subprocess.TimeoutExpired([], 12)
        self.assertRaises(ValueError, self.read)


class TestMembers(unittest.TestCase):
    def setUp(self):
        self.rows = [dict(name="Pat", memberGroupNick="P", openDingtalkId="open"),
                     dict(name="Pat", memberDingtalkId="unsafe"), dict(name="Other", openDingtalkId="o")]
        self.bucket = dict(complete=True, hasMore=False, count=3, partial=False, failedCount=0, failures=[])
        self.page = dict(conversationId="cid", complete=True, hasMore=False, counts=dict(users=3),
                         users=self.rows, buckets=dict(users=self.bucket), failedCount=0, partial=False, failures=[])
        self.lookup = dict(success=True, user_id="user", errorCode=0)
        mock = patch.object(subprocess, "run", side_effect=self.run_cli)
        self.cli = mock.start()
        self.addCleanup(mock.stop)

    def run_cli(self, args, **kwargs):
        if "+chat-members-list" in args:
            self.assertIn("--conversation-id", args)
            self.assertIn("cid", args)
            self.assertIn("user", args)
            return done(self.page)
        self.assertIn("get-by-open-dingtalk-id", args)
        self.assertEqual(args[args.index("--id")+1], "open")
        return done(self.lookup)

    def test_ignore_missing_and_ambiguous_names_even_if_other_member_lacks_id(self):
        self.assertEqual(media.group_members("dws", "cid", ["Pat", "P", "Missing", "P"]), [("user", {"P"})])
        self.assertEqual(self.cli.call_count, 2)

    def test_incomplete_page_never_resolves_any_name(self):
        for obj in [self.bucket, self.page]:
            for fields in [dict(hasMore=True), dict(complete=False), dict(partial=True),
                           dict(nextCursor="x"), dict(failedCount=1), dict(failures=["read"])]:
                with patch.dict(obj, fields):
                    self.assertRaises(ValueError, media.group_members, "dws", "cid", ["P"])
        for obj, fields in [(self.page, dict(conversationId="x")), (self.page, dict(counts={"users":1})),
                            (self.bucket, dict(count=4))]:
            with patch.dict(obj, fields):
                self.assertRaises(ValueError, media.group_members, "dws", "cid", ["P"])

    def test_contact_failure_never_uses_other_identifiers(self):
        for data in [dict(success=False), dict(user_id=""), dict(errorCode=7), dict(user_id="all,other")]:
            with patch.dict(self.lookup, data):
                self.assertRaises(ValueError, media.group_members, "dws", "cid", ["P"])
