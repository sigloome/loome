#!/usr/bin/env python3
"""Syntax check of extract_metrics.py. Run: python3 metrics/test_extract_metrics.py"""
import re
import unittest
from pathlib import Path

SRC = Path(__file__).with_name("extract_metrics.py")


class Python311(unittest.TestCase):
    def test_no_nested_double_quotes_in_f_strings(self):
        """Before Python 3.12 a replacement field cannot reuse the quote of its f-string."""
        bad = [no for no, line in enumerate(SRC.read_text(encoding="utf-8").splitlines(), 1)
               if re.search(r'\bf"[^"]*\{[^}"]*"[^"]*"[^}]*\}', line)]
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
