"""Booth Excel importer (PART NO / BOOTH_NAME)."""

from pathlib import Path

import booth_import

FIXTURE = Path(__file__).resolve().parents[1] / "docs" / "fixtures" / "booth_import_sample.xlsx"


def test_fixture_exists():
    assert FIXTURE.is_file(), f"Missing fixture: {FIXTURE}"


def test_parse_fixture_row_count():
    rows, errors = booth_import.parse_booth_rows(FIXTURE.read_bytes())
    assert len(rows) >= 50, f"expected many booths, got {len(rows)}"
    assert all(r["booth_no"] and r["booth_add_en"] for r in rows)


def test_normalizes_float_part_no():
    rows, _ = booth_import.parse_booth_rows(FIXTURE.read_bytes())
    nos = {r["booth_no"] for r in rows}
    assert "25" in nos or any(n.startswith("25") for n in nos)


def test_empty_file_errors():
    rows, errors = booth_import.parse_booth_rows(b"")
    assert rows == []
    assert errors