"""Field Records column values for filtering (mirrors web getRecordCellValue)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

EMPTY_FILTER_VALUE = "__empty__"

_SURVEY_STARTED_META = "_surveyStartedAt"
_SURVEY_ENDED_META = "_surveyEndedAt"


def parse_column_filters_json(raw: str | None) -> dict[str, list[str]]:
    if not raw or not str(raw).strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, list[str]] = {}
    for key, val in data.items():
        if isinstance(val, list):
            out[str(key)] = [str(item) for item in val]
    return out


def _parse_dynamic_answers(raw: str | None) -> dict[str, str]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in parsed.items():
        if value is None:
            continue
        out[str(key)] = value if isinstance(value, str) else json.dumps(value)
    return out


def _format_date(value: str | None) -> str:
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.strftime("%m/%d/%Y")
    except ValueError:
        return value


def _format_datetime(value: str | None) -> str:
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.strftime("%m/%d/%Y, %I:%M:%S %p")
    except ValueError:
        return value


def _survey_duration_display(dynamic: dict[str, str]) -> str:
    start = dynamic.get(_SURVEY_STARTED_META)
    end = dynamic.get(_SURVEY_ENDED_META)
    if not start or not end:
        return ""
    try:
        s = datetime.fromisoformat(start.replace("Z", "+00:00"))
        e = datetime.fromisoformat(end.replace("Z", "+00:00"))
        sec = int((e - s).total_seconds())
        if sec < 0:
            return ""
        return f"{sec // 60}:{sec % 60:02d}"
    except ValueError:
        return ""


def field_record_cell_value(survey: Any, column_key: str) -> str:
    dynamic = _parse_dynamic_answers(getattr(survey, "dynamic_answers", None))

    if column_key in (_SURVEY_STARTED_META, "survey_start"):
        return _format_datetime(dynamic.get(_SURVEY_STARTED_META))
    if column_key in (_SURVEY_ENDED_META, "survey_end"):
        return _format_datetime(dynamic.get(_SURVEY_ENDED_META))
    if column_key == "audio":
        has_audio = getattr(survey, "audio_url", None) or getattr(survey, "audio_base64", None)
        return "Recorded" if has_audio else ""
    if column_key == "geotag":
        lat = getattr(survey, "latitude", None)
        lon = getattr(survey, "longitude", None)
        if lat is not None and lon is not None:
            return f"{float(lat):.5f}, {float(lon):.5f}"
        return ""

    if column_key in dynamic and dynamic[column_key]:
        return dynamic[column_key]

    static_readers: dict[str, Any] = {
        "id": lambda s: str(getattr(s, "id", "")),
        "au_name": lambda s: (getattr(s, "surveyor_name", None) or ""),
        "submission_date": lambda s: _format_date(str(getattr(s, "created_at", "") or "")),
        "team_code": lambda s: (getattr(s, "surveyor_mobile", None) or ""),
        "voter_of_constituency": lambda s: (getattr(s, "assembly", None) or ""),
        "assembly_col": lambda s: (getattr(s, "assembly", None) or ""),
        "village": lambda s: (getattr(s, "gba_ward", None) or ""),
        "survey_duration": lambda s: _survey_duration_display(_parse_dynamic_answers(getattr(s, "dynamic_answers", None))),
        "name": lambda s: (getattr(s, "interviewer_name", None) or ""),
        "mobile": lambda s: (getattr(s, "interviewer_mobile", None) or ""),
        "gender": lambda s: (getattr(s, "interviewer_gender", None) or ""),
        "age": lambda s: (getattr(s, "interviewer_age", None) or ""),
        "highest_qualification": lambda s: (getattr(s, "interviewer_education", None) or ""),
        "religion": lambda s: (getattr(s, "interviewer_community", None) or ""),
        "caste_list": lambda s: (getattr(s, "interviewer_caste", None) or ""),
        "job_type": lambda s: (getattr(s, "interviewer_work", None) or ""),
        "polling_station": lambda s: " / ".join(
            part
            for part in [
                getattr(s, "polling_station_name", None) or "",
                getattr(s, "polling_station_number", None) or "",
            ]
            if part
        ),
    }

    reader = static_readers.get(column_key)
    if reader:
        return str(reader(survey) or "")

    return str(dynamic.get(column_key, "") or "")


def survey_matches_column_filters(survey: Any, filters: dict[str, list[str]]) -> bool:
    if not filters:
        return True
    for col, selected in filters.items():
        if not selected:
            continue
        value = field_record_cell_value(survey, col).strip()
        display = value if value else EMPTY_FILTER_VALUE
        allowed = set(selected)
        if EMPTY_FILTER_VALUE in allowed and not value:
            continue
        if display not in allowed and value not in allowed:
            return False
    return True


def distinct_column_values(
    surveys: list[Any],
    column_key: str,
    *,
    search: str = "",
    limit: int = 30,
    offset: int = 0,
) -> tuple[list[str], int]:
    seen: set[str] = set()
    ordered: list[str] = []
    for survey in surveys:
        raw = field_record_cell_value(survey, column_key).strip()
        label = raw if raw else EMPTY_FILTER_VALUE
        if label in seen:
            continue
        seen.add(label)
        ordered.append(label)
    ordered.sort(key=lambda v: (v == EMPTY_FILTER_VALUE, v.lower()))

    term = (search or "").strip().lower()
    if term:
        filtered = []
        for item in ordered:
            needle = "" if item == EMPTY_FILTER_VALUE else item
            if term in needle.lower() or (item == EMPTY_FILTER_VALUE and "empty" in term):
                filtered.append(item)
        ordered = filtered

    total = len(ordered)
    page = ordered[offset : offset + limit] if limit > 0 else ordered[offset:]
    return page, total