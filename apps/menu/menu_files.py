"""Files of the menu import and export (PQ-065, owner 2026-12-11): Excel
(.xlsx) and CSV by Botera's template.

Only reading and writing a table of cells lives here; what the columns mean
and what is written to the menu — ``apps/menu/menu_import.py``. A file is the
owner's upload: its size, its unpacked size and its rows are limited before
anything is parsed, and a text cell is written so that Excel never takes it
for a formula.
"""

from __future__ import annotations

import csv
import io
import zipfile
from datetime import date, datetime
from decimal import Decimal

from core.i18n import _

XLSX, CSV = "xlsx", "csv"
FORMATS = (XLSX, CSV)
MAX_BYTES = 2 * 1024 * 1024
# An .xlsx is a zip: what it unpacks to is checked before openpyxl reads it.
MAX_UNPACKED = 30 * 1024 * 1024
MAX_ROWS = 5000
MAX_COLUMNS = 60
# Excel runs a cell that starts with one of these as a formula.
FORMULA_START = ("=", "+", "-", "@")
CSV_DELIMITERS = (";", ",", "\t")


class MenuFileError(Exception):
    """The file cannot be read; the message is for the person."""


def file_format(name: str) -> str:
    lowered = (name or "").lower()
    for kind in FORMATS:
        if lowered.endswith(f".{kind}"):
            return kind
    raise MenuFileError(_("Нужен файл Excel (.xlsx) или CSV (.csv)."))


def read_rows(name: str, content: bytes) -> list[list]:
    """The file's rows as lists of cell values (text, numbers or None)."""

    if len(content) > MAX_BYTES:
        raise MenuFileError(_("Файл больше 2 МБ — разделите меню на несколько файлов."))
    kind = file_format(name)
    rows = _read_xlsx(content) if kind == XLSX else _read_csv(content)
    if len(rows) > MAX_ROWS + 1:
        raise MenuFileError(_("В файле больше {limit} строк.", limit=MAX_ROWS))
    return rows


def _read_xlsx(content: bytes) -> list[list]:
    from openpyxl import load_workbook

    try:
        with zipfile.ZipFile(io.BytesIO(content)) as packed:
            unpacked = sum(entry.file_size for entry in packed.infolist())
    except zipfile.BadZipFile:
        raise MenuFileError(_("Файл Excel не читается — сохраните его заново как .xlsx.")) from None
    if unpacked > MAX_UNPACKED:
        raise MenuFileError(_("Файл Excel слишком большой внутри — сохраните только меню."))
    try:
        book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception:  # openpyxl raises many kinds for a broken file
        raise MenuFileError(_("Файл Excel не читается — сохраните его заново как .xlsx.")) from None
    try:
        sheet = book.worksheets[0] if book.worksheets else None
        if sheet is None:
            return []
        rows = []
        for row in sheet.iter_rows(values_only=True):
            if len(rows) > MAX_ROWS + 1:
                break
            rows.append([_xlsx_value(value) for value in row[:MAX_COLUMNS]])
        return rows
    finally:
        book.close()


def _xlsx_value(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        # 120.5 stays 120.5, not 120.50000000000001.
        return Decimal(repr(value))
    return value


def _decode(content: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise MenuFileError(_("CSV не читается — сохраните его в UTF-8."))


def _read_csv(content: bytes) -> list[list]:
    text = _decode(content)
    first = text.split("\n", 1)[0]
    delimiter = max(CSV_DELIMITERS, key=first.count)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    rows = []
    try:
        for row in reader:
            if len(rows) > MAX_ROWS + 1:
                break
            rows.append(row[:MAX_COLUMNS])
    except csv.Error:
        raise MenuFileError(_("CSV не читается — проверьте кавычки в ячейках.")) from None
    return rows


def as_text(value) -> str:
    """A cell as text: trimmed, a written-out number without «.0», a quote
    that kept a formula sign from Excel dropped."""

    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal):
        return format(value.normalize(), "f") if value == value.to_integral_value() else str(value)
    text = str(value).replace(" ", " ").strip()
    if text.startswith("'") and text[1:2] in FORMULA_START:
        return text[1:]
    return text


def write_rows(kind: str, header: list[str], rows: list[list]) -> bytes:
    return _write_xlsx(header, rows) if kind == XLSX else _write_csv(header, rows)


def _write_xlsx(header: list[str], rows: list[list]) -> bytes:
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = _("Меню")[:31]
    for row_number, row in enumerate([header, *rows], start=1):
        for column, value in enumerate(row, start=1):
            if value is None or value == "":
                continue
            cell = sheet.cell(row=row_number, column=column)
            if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
                cell.value = value
            else:
                # A text cell stays text: «=…» is not run as a formula.
                cell.value = str(value)
                cell.data_type = "s"
    sheet.freeze_panes = "A2"
    for column, title in enumerate(header, start=1):
        width = min(max(len(str(title)) + 2, 12), 40)
        sheet.column_dimensions[sheet.cell(row=1, column=column).column_letter].width = width
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def _csv_cell(value) -> str:
    if value is None:
        return ""
    text = as_text(value) if isinstance(value, (int, Decimal)) else str(value)
    if text.startswith(FORMULA_START) and not isinstance(value, (int, Decimal)):
        return "'" + text
    return text


def _write_csv(header: list[str], rows: list[list]) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", lineterminator="\r\n")
    for row in [header, *rows]:
        writer.writerow([_csv_cell(value) for value in row])
    # With the mark Excel opens UTF-8 right; «;» is what Excel in Ukraine splits by.
    return out.getvalue().encode("utf-8-sig")
