"""`summary.xlsx`: a convenience workbook copy of summary.csv (one "summary" sheet, with duplicate highlighting).

Numbers are written as numbers, text that a spreadsheet would run as a formula is stored as plain text, and control
characters are stripped (openpyxl rejects them). summary.csv stays the source of truth.
"""

from __future__ import annotations

import csv
import re
from pathlib import Path

import highlight

_NUMBER = re.compile(r"^-?(0|[1-9]\d{0,14})(\.\d{1,10})?$")
_TEXT_COLUMNS = {"org", "repo", "project_name", "default_branch", "measured_branch", "primary_language",
                 "languages_breakdown", "error", "error_class"}
_FORMULA_START = ("=", "+", "-", "@")


def _cell(sheet, value: str, text_only: bool):
    """Spreadsheet cell: control characters stripped (openpyxl rejects them), numbers as numbers, and text that
    a spreadsheet would execute as a formula stored as plain text."""
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

    value = ILLEGAL_CHARACTERS_RE.sub("", value)
    if not text_only and _NUMBER.match(value):
        return float(value) if "." in value else int(value)
    cell = WriteOnlyCell(sheet, value=value)
    if value.startswith(_FORMULA_START):
        cell.data_type = "s"
    return cell


def _fill_cell(sheet, cell, color: str):
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import PatternFill

    if isinstance(cell, (int, float, str)):
        cell = WriteOnlyCell(sheet, value=cell)
    cell.fill = PatternFill(start_color=color, end_color=color, fill_type="solid")
    return cell


def _header_cell(sheet, name: str):
    """Summary header cell, with a hover note when the column packs several numbers (see highlight.HEADER_NOTES)."""
    from openpyxl.cell import WriteOnlyCell

    value = _cell(sheet, name, True)
    comment = highlight.header_comment(name)
    if comment is None:
        return value
    # text_only: _cell gives a plain string, or an already-built cell when the name looks like a formula
    cell = WriteOnlyCell(sheet, value=value) if isinstance(value, str) else value
    cell.comment = comment
    return cell


def _append_csv(sheet, path: Path, fills=None) -> None:
    """``fills(header, line)`` -> {column index: hex colour}, to colour individual cells."""
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.reader(handle)
        header = next(reader, [])
        sheet.append([_header_cell(sheet, h) for h in header])
        text_cols = {i for i, h in enumerate(header) if h in _TEXT_COLUMNS}
        for line in reader:
            cells = [_cell(sheet, v, i in text_cols) for i, v in enumerate(line)]
            if fills is not None:
                for i, color in fills(header, line).items():
                    if i < len(cells):
                        cells[i] = _fill_cell(sheet, cells[i], color)
            sheet.append(cells)


def write_workbook(summary_csv: Path) -> Path | None:
    """summary.xlsx = sheet "summary" (summary.csv), highlighted per highlight.summary_fills.

    Raises on failure: the caller logs it, so a spreadsheet problem cannot abort the run."""
    try:
        import openpyxl
    except ImportError:
        return None
    workbook = openpyxl.Workbook(write_only=True)  # streams rows, so a big summary stays out of memory
    _append_csv(workbook.create_sheet("summary"), summary_csv, fills=highlight.summary_fills)
    xlsx_path = summary_csv.with_suffix(".xlsx")
    workbook.save(xlsx_path)
    return xlsx_path
