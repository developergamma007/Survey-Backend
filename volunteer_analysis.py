"""Volunteer analysis aggregates and column filters (mirrors web VolunteerAnalysisTab)."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Callable

import json

from field_record_columns import EMPTY_FILTER_VALUE

UNASSIGNED_ASSEMBLY_SCOPE = "__unassigned__"
UNASSIGNED_WARD_SCOPE = "__unassigned__"


def effective_assembly_for_survey(survey: Any, ward_to_assembly: dict[str, str]) -> str:
    stored = _normalise(getattr(survey, "assembly", None), "")
    if stored:
        return stored
    raw = getattr(survey, "dynamic_answers", None)
    try:
        dynamic = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        dynamic = {}
    if isinstance(dynamic, dict):
        from_json = str(dynamic.get("voter_of_constituency") or "").strip()
        if from_json:
            return from_json
    ward = _normalise(getattr(survey, "gba_ward", None), "")
    if ward and ward in ward_to_assembly:
        return ward_to_assembly[ward]
    return ""


def _normalise(value: str | None, fallback: str = "") -> str:
    text = (value or "").strip()
    return text or fallback


def _ist_day_key(iso: str) -> str:
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        # Asia/Kolkata offset +5:30 — use astimezone if available
        try:
            from zoneinfo import ZoneInfo

            dt = dt.astimezone(ZoneInfo("Asia/Kolkata"))
        except Exception:
            pass
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return iso[:10] if iso else ""


def _format_ist_day(day_key: str) -> str:
    try:
        y, m, d = (int(p) for p in day_key.split("-"))
        dt = datetime(y, m, d, tzinfo=timezone.utc)
        return dt.strftime("%d %b %Y")
    except (ValueError, TypeError):
        return day_key


def _as_ist(iso: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        from zoneinfo import ZoneInfo

        return dt.astimezone(ZoneInfo("Asia/Kolkata"))
    except Exception:
        return dt


def _format_latest(iso: str | None) -> str:
    if not iso:
        return "-"
    dt = _as_ist(iso)
    if dt is None:
        return "-"
    return dt.strftime("%d %b %Y, %I:%M:%S %p")


def filter_by_assembly_selection(
    rows: list[Any],
    mode: str,
    selected: list[str],
    assembly_for_row: Callable[[Any], str],
) -> list[Any]:
    mode = (mode or "all").strip().lower()
    if mode == "all":
        return rows
    if mode == "none":
        return []
    selected_set = set(selected)
    out: list[Any] = []
    for row in rows:
        asm = assembly_for_row(row).strip()
        if not asm:
            if UNASSIGNED_ASSEMBLY_SCOPE in selected_set:
                out.append(row)
        elif asm in selected_set:
            out.append(row)
    return out


def filter_by_ward_selection(
    rows: list[Any],
    mode: str,
    selected: list[str],
    ward_for_row: Callable[[Any], str],
) -> list[Any]:
    mode = (mode or "all").strip().lower()
    if mode == "all":
        return rows
    if mode == "none":
        return []
    selected_set = set(selected)
    out: list[Any] = []
    for row in rows:
        ward = ward_for_row(row).strip()
        if not ward:
            if UNASSIGNED_WARD_SCOPE in selected_set:
                out.append(row)
        elif ward in selected_set:
            out.append(row)
    return out


def _increment_gender(agg: dict[str, Any], gender: str | None) -> None:
    value = (gender or "").strip().lower()
    if value.startswith("m"):
        agg["male"] += 1
    elif value.startswith("f"):
        agg["female"] += 1
    else:
        agg["other"] += 1


def _booth_label(row: Any) -> str:
    booth_no = _normalise(getattr(row, "polling_station_number", None), "")
    booth_name = _normalise(getattr(row, "polling_station_name", None), "")
    if booth_no and booth_name:
        return f"{booth_no} - {booth_name}"
    if booth_no or booth_name:
        return booth_no or booth_name
    return "Unknown booth"


def _surveyor_list(points: list[Any]) -> str:
    labels: dict[str, str] = {}
    for row in points:
        name = _normalise(getattr(row, "surveyor_name", None), "Unassigned surveyor")
        mobile = _normalise(getattr(row, "surveyor_mobile", None), "-")
        labels[f"{name}::{mobile}"] = f"{name} ({mobile if mobile != '-' else '—'})"
    return ", ".join(labels.values())


def aggregate_rows(
    surveys: list[Any],
    view: str,
    assembly_for_row: Callable[[Any], str],
) -> list[dict[str, Any]]:
    view = (view or "surveyor").strip().lower()
    aggregated: dict[str, dict[str, Any]] = {}

    for row in surveys:
        asm = assembly_for_row(row) or _normalise(getattr(row, "assembly", None), "Unassigned assembly")
        ward = _normalise(getattr(row, "gba_ward", None), "Unassigned ward")

        if view == "surveyor":
            name = _normalise(getattr(row, "surveyor_name", None), "Unassigned surveyor")
            mobile = _normalise(getattr(row, "surveyor_mobile", None), "-")
            key = f"{name}::{mobile}"
            current = aggregated.get(key)
            if not current:
                current = {
                    "id": key,
                    "name": name,
                    "mobile": mobile,
                    "assembly": "",
                    "ward": "",
                    "boothLabel": "",
                    "surveyorList": "",
                    "responses": 0,
                    "surveyors": 1,
                    "gpsTagged": 0,
                    "male": 0,
                    "female": 0,
                    "other": 0,
                    "latest": None,
                    "points": [],
                }
        elif view == "ward":
            key = f"{asm}::{ward}"
            current = aggregated.get(key)
            if not current:
                current = {
                    "id": key,
                    "name": ward,
                    "mobile": "",
                    "assembly": asm,
                    "ward": ward,
                    "boothLabel": "",
                    "surveyorList": "",
                    "responses": 0,
                    "surveyors": 0,
                    "gpsTagged": 0,
                    "male": 0,
                    "female": 0,
                    "other": 0,
                    "latest": None,
                    "points": [],
                }
        elif view == "date":
            day = _ist_day_key(str(getattr(row, "created_at", "") or ""))
            key = day
            current = aggregated.get(key)
            if not current:
                current = {
                    "id": key,
                    "name": _format_ist_day(day),
                    "mobile": "",
                    "assembly": "",
                    "ward": "",
                    "boothLabel": "",
                    "surveyorList": "",
                    "responses": 0,
                    "surveyors": 0,
                    "gpsTagged": 0,
                    "male": 0,
                    "female": 0,
                    "other": 0,
                    "latest": None,
                    "points": [],
                }
        else:  # booth
            booth = _booth_label(row)
            key = f"{asm}::{ward}::{booth}"
            current = aggregated.get(key)
            if not current:
                current = {
                    "id": key,
                    "name": booth,
                    "mobile": "",
                    "assembly": asm,
                    "ward": ward,
                    "boothLabel": booth,
                    "surveyorList": "",
                    "responses": 0,
                    "surveyors": 0,
                    "gpsTagged": 0,
                    "male": 0,
                    "female": 0,
                    "other": 0,
                    "latest": None,
                    "points": [],
                }

        current["responses"] += 1
        lat = getattr(row, "latitude", None)
        lon = getattr(row, "longitude", None)
        if lat is not None and lon is not None:
            current["gpsTagged"] += 1
        _increment_gender(current, getattr(row, "interviewer_gender", None))
        current["points"].append(row)
        created = str(getattr(row, "created_at", "") or "")
        if created and (not current["latest"] or created > current["latest"]):
            current["latest"] = created
        aggregated[key] = current

    rows = list(aggregated.values())
    if view in {"ward", "date", "booth"}:
        for item in rows:
            surveyor_ids = set()
            for p in item["points"]:
                name = _normalise(getattr(p, "surveyor_name", None), "Unassigned surveyor")
                mobile = _normalise(getattr(p, "surveyor_mobile", None), "-")
                surveyor_ids.add(f"{name}::{mobile}")
            item["surveyors"] = len(surveyor_ids)
    if view == "booth":
        for item in rows:
            item["surveyorList"] = _surveyor_list(item["points"])

    for item in rows:
        item.pop("points", None)
        item["latestDisplay"] = _format_latest(item.get("latest"))

    return rows


def analysis_cell_value(row: dict[str, Any], column_key: str) -> str:
    if column_key == "latest":
        return str(row.get("latestDisplay") or _format_latest(row.get("latest")))
    if column_key in row:
        val = row[column_key]
        if val is None:
            return ""
        return str(val)
    return ""


def analysis_matches_column_filters(row: dict[str, Any], filters: dict[str, list[str]]) -> bool:
    if not filters:
        return True
    for col, selected in filters.items():
        if not selected:
            continue
        value = analysis_cell_value(row, col).strip()
        display = value if value else EMPTY_FILTER_VALUE
        allowed = set(selected)
        if EMPTY_FILTER_VALUE in allowed and not value:
            continue
        if display not in allowed and value not in allowed:
            return False
    return True


def sort_analysis_rows(rows: list[dict[str, Any]], sort: str) -> list[dict[str, Any]]:
    sort = (sort or "responses").strip().lower()
    if sort == "name":
        return sorted(rows, key=lambda r: str(r.get("name") or "").lower())
    if sort == "latest":
        return sorted(
            rows,
            key=lambda r: str(r.get("latest") or ""),
            reverse=True,
        )
    return sorted(
        rows,
        key=lambda r: (-int(r.get("responses") or 0), str(r.get("name") or "").lower()),
    )


def analysis_distinct_column_values(
    rows: list[dict[str, Any]],
    column_key: str,
    *,
    search: str = "",
    limit: int = 30,
    offset: int = 0,
) -> tuple[list[str], int]:
    seen: set[str] = set()
    ordered: list[str] = []
    for row in rows:
        raw = analysis_cell_value(row, column_key).strip()
        label = raw if raw else EMPTY_FILTER_VALUE
        if label in seen:
            continue
        seen.add(label)
        ordered.append(label)
    ordered.sort(key=lambda v: (v == EMPTY_FILTER_VALUE, v.lower()))
    term = (search or "").strip().lower()
    if term:
        ordered = [
            item
            for item in ordered
            if term in ("" if item == EMPTY_FILTER_VALUE else item).lower()
            or (item == EMPTY_FILTER_VALUE and "empty" in term)
        ]
    total = len(ordered)
    page = ordered[offset : offset + limit] if limit > 0 else ordered[offset:]
    return page, total