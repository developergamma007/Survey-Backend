"""Import polling stations from Excel (PART NO, BOOTH_NAME)."""

from __future__ import annotations

import re
from io import BytesIO
from typing import Any

from openpyxl import load_workbook

PART_ALIASES = frozenset({"part no", "part_no", "booth no", "booth_no", "ps no", "part number"})
NAME_ALIASES = frozenset({"booth_name", "booth name", "polling station", "booth address", "name"})


def _norm_header(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _norm_booth_no(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value == int(value):
        return str(int(value))
    text = str(value).strip()
    if text.endswith(".0") and text[:-2].isdigit():
        return text[:-2]
    return text


def _norm_name(value: Any) -> str:
    if value is None:
        return ""
    return str(value).replace("\r\n", "\n").strip()


def parse_booth_rows(file_bytes: bytes) -> tuple[list[dict[str, str]], list[str]]:
    """Return ([{booth_no, booth_add_en}], errors)."""
    errors: list[str] = []
    if not file_bytes:
        return [], ["Empty spreadsheet"]
    try:
        wb = load_workbook(BytesIO(file_bytes), read_only=True, data_only=True)
    except Exception:
        return [], ["Invalid or empty Excel file"]
    ws = wb.active
    rows_iter = ws.iter_rows(values_only=True)
    try:
        header_row = next(rows_iter)
    except StopIteration:
        return [], ["Empty spreadsheet"]

    headers = [_norm_header(cell) for cell in header_row]
    part_idx = None
    name_idx = None
    for i, h in enumerate(headers):
        if h in PART_ALIASES:
            part_idx = i
        if h in NAME_ALIASES:
            name_idx = i
    if part_idx is None or name_idx is None:
        return [], ["Header row must include PART NO and BOOTH_NAME columns"]

    by_no: dict[str, str] = {}
    for row_num, row in enumerate(rows_iter, start=2):
        if not row:
            continue
        part = _norm_booth_no(row[part_idx] if part_idx < len(row) else None)
        name = _norm_name(row[name_idx] if name_idx < len(row) else None)
        if not part and not name:
            continue
        if not part:
            errors.append(f"Row {row_num}: missing PART NO")
            continue
        if not name:
            errors.append(f"Row {row_num}: missing BOOTH_NAME")
            continue
        if part in by_no:
            errors.append(f"Row {row_num}: duplicate PART NO {part} (overwriting)")
        by_no[part] = name

    parsed = [{"booth_no": k, "booth_add_en": v} for k, v in by_no.items()]
    return parsed, errors