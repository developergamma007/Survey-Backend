"""Import polling stations from Excel (column A = booth/PART NO, column B = BOOTH_NAME)."""

from __future__ import annotations

import re
from io import BytesIO
from typing import Any

PART_ALIASES = frozenset(
    {
        "part no",
        "part_no",
        "partno",
        "part number",
        "booth no",
        "booth_no",
        "booth number",
        "ps no",
        "ps_no",
        "s no",
        "sl no",
        "serial no",
    }
)
NAME_ALIASES = frozenset(
    {
        "booth_name",
        "booth name",
        "boothname",
        "polling station",
        "polling station name",
        "booth address",
        "name",
        "address",
    }
)


def _norm_header(value: Any) -> str:
    text = str(value or "").strip().lower()
    text = re.sub(r"[_\-]+", " ", text)
    text = re.sub(r"[^\w\s]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _header_matches_part(header: str) -> bool:
    if header in PART_ALIASES:
        return True
    if "part" in header and "no" in header:
        return True
    if header in {"booth no", "booth number", "ps no"}:
        return True
    return header.endswith(" no") and "booth" in header


def _header_matches_name(header: str) -> bool:
    if header in NAME_ALIASES:
        return True
    if "booth" in header and "name" in header:
        return True
    if "polling" in header and "station" in header:
        return True
    return False


def _norm_booth_no(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value:  # NaN
            return ""
        if value == int(value):
            return str(int(value))
        return str(value).strip()
    text = str(value).strip()
    if not text:
        return ""
    if text.endswith(".0") and text[:-2].isdigit():
        return text[:-2]
    return text


def _norm_name(value: Any) -> str:
    if value is None:
        return ""
    return str(value).replace("\r\n", "\n").strip()


def _resolve_columns(headers: list[str]) -> tuple[int | None, int | None]:
    part_idx = None
    name_idx = None
    for i, h in enumerate(headers):
        if _header_matches_part(h):
            part_idx = i
        if _header_matches_name(h):
            name_idx = i
    if part_idx is None and name_idx is None and len(headers) >= 2:
        # Common export: column A = number, column B = name (even if headers are odd)
        first, second = headers[0], headers[1]
        if _header_matches_part(first) or first.isdigit() or "no" in first:
            part_idx = 0
        if _header_matches_name(second) or part_idx == 0:
            name_idx = 1
    if part_idx is None and name_idx is not None and len(headers) >= 2:
        part_idx = 0 if name_idx != 0 else 1
    if name_idx is None and part_idx is not None and len(headers) >= 2:
        name_idx = 1 if part_idx != 1 else 0
    return part_idx, name_idx


def parse_booth_rows(file_bytes: bytes) -> tuple[list[dict[str, str]], list[str]]:
    """Return ([{booth_no, booth_add_en}], errors)."""
    errors: list[str] = []
    if not file_bytes:
        return [], ["Empty spreadsheet"]

    try:
        from openpyxl import load_workbook
    except ImportError:
        return [], ["Server missing openpyxl — install Python dependency openpyxl on the API host"]

    try:
        wb = load_workbook(BytesIO(file_bytes), read_only=True, data_only=True)
    except Exception:
        return [], ["Invalid or empty Excel file (.xlsx required)"]

    ws = wb.active
    rows_iter = ws.iter_rows(values_only=True)
    try:
        header_row = next(rows_iter)
    except StopIteration:
        return [], ["Empty spreadsheet"]

    headers = [_norm_header(cell) for cell in header_row]
    part_idx, name_idx = _resolve_columns(headers)
    if part_idx is None or name_idx is None:
        return [], [
            "Could not find booth number and name columns. "
            "Use a header row with PART NO (column A) and BOOTH_NAME (column B), or only those two columns.",
        ]

    by_no: dict[str, str] = {}
    for row_num, row in enumerate(rows_iter, start=2):
        if not row:
            continue
        cells = list(row)
        part = _norm_booth_no(cells[part_idx] if part_idx < len(cells) else None)
        name = _norm_name(cells[name_idx] if name_idx < len(cells) else None)
        if not part and not name:
            continue
        if not part:
            errors.append(f"Row {row_num}: missing booth number (PART NO)")
            continue
        if not name:
            errors.append(f"Row {row_num}: missing booth name (BOOTH_NAME)")
            continue
        if part in by_no and by_no[part] != name:
            errors.append(f"Row {row_num}: duplicate booth number {part} (keeping latest name)")
        by_no[part] = name

    def sort_key(no: str) -> tuple[int, str]:
        try:
            return (0, f"{int(no):08d}")
        except ValueError:
            return (1, no)

    parsed = [
        {"booth_no": k, "booth_add_en": v}
        for k, v in sorted(by_no.items(), key=lambda item: sort_key(item[0]))
    ]
    if not parsed:
        return [], errors or ["No booth rows found below the header"]
    return parsed, errors