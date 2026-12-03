"""summary.xlsx writer: one "summary" sheet, numbers as numbers, formulas and control characters neutralised."""

from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

import summary_xlsx


class WorkbookCellTests(unittest.TestCase):
    def test_control_chars_numbers_and_formulas(self):
        try:
            import openpyxl
        except ImportError:
            self.skipTest("openpyxl not installed")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "summary.csv"
            with path.open("w", newline="") as fh:
                csv.writer(fh).writerows([
                    ["org", "repo", "loc", "error"],
                    ["o", "123", "120", "bad\x07 text"],
                    ["o", "r", "007", '=HYPERLINK("http://evil")'],
                ])
            wb = openpyxl.load_workbook(summary_xlsx.write_workbook(path))
        self.assertEqual(wb.sheetnames, ["summary"])
        sheet = wb["summary"]
        self.assertEqual(sheet["C2"].value, 120)  # numbers stay numbers
        self.assertEqual(sheet["B2"].value, "123")  # text columns stay text
        self.assertEqual(sheet["D2"].value, "bad text")  # control characters stripped
        self.assertEqual(sheet["C3"].value, "007")  # leading zero is not a number
        self.assertEqual(sheet["D3"].value, '=HYPERLINK("http://evil")')
        self.assertEqual(sheet["D3"].data_type, "s")  # stored as text, never executed


if __name__ == "__main__":
    unittest.main()
