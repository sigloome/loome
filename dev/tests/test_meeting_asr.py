"""[IN-408af911.AC2] Local-only bounded audio transcription."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from adapters.dingtalk.meeting import asr as bot_asr


class RecordingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.audio = self.root / "voice.m4a"
        self.audio.write_bytes(b"fixture")

    def test_missing_model_does_not_download(self):
        with self.assertRaisesRegex(RuntimeError, "model"):
            bot_asr.transcribe(self.audio, self.root)

    def test_rejects_links_and_oversized_inputs(self):
        link = self.root / "link.m4a"
        link.symlink_to(self.audio)
        with self.assertRaises(ValueError):
            bot_asr.transcribe(link, self.root)
        with patch.object(bot_asr, "MAX_FILE_BYTES", 3):
            with self.assertRaises(ValueError):
                bot_asr.transcribe(self.audio, self.root)

    def test_ordered_chunks_and_silence(self):
        with patch.object(bot_asr, "_decode", return_value=iter(["第一段", "", "第二段"])):
            self.assertEqual(bot_asr.transcribe(self.audio, self.root), "第一段\n第二段")
        with patch.object(bot_asr, "_decode", return_value=iter(["  "])):
            with self.assertRaises(ValueError):
                bot_asr.transcribe(self.audio, self.root)

    def test_no_partial_transcript_on_decoding_failure(self):
        def broken():
            yield "first"
            raise ValueError("invalid media")
        with patch.object(bot_asr, "_decode", return_value=broken()):
            with self.assertRaisesRegex(ValueError, "invalid media"):
                bot_asr.transcribe(self.audio, self.root)
