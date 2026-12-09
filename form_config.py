"""Survey form field visibility configuration."""

from __future__ import annotations

import json
from copy import deepcopy

DEFAULT_FORM_CONFIG: dict = {
        "surveyorFields": {
        "ward": True,
        "pollingStation": True,
        "surveyorName": True,
        "surveyorMobile": True,
    },
    "voterFields": {
        "interviewerName": True,
        "interviewerAge": True,
        "interviewerGender": True,
        "interviewerCaste": True,
        "interviewerCommunity": True,
        "interviewerMobile": True,
        "interviewerEducation": True,
        "interviewerWork": True,
        "interviewerHouseholdIncome": True,
        "interviewerCurrentAddress": True,
        "voterOfConstituency": True,
    },
    "enableVoterSearch": True,
    "manualEntryWhenApiEmpty": True,
}


def _pick_known_field_flags(raw_map: dict | None, defaults: dict[str, bool]) -> dict[str, bool]:
    out = deepcopy(defaults)
    if not isinstance(raw_map, dict):
        return out
    for key in defaults:
        if key in raw_map:
            out[key] = bool(raw_map[key])
    return out


def normalize_form_config(raw: dict | None) -> dict:
    base = deepcopy(DEFAULT_FORM_CONFIG)
    if not raw:
        return base
    if isinstance(raw.get("surveyorFields"), dict):
        base["surveyorFields"] = _pick_known_field_flags(raw["surveyorFields"], base["surveyorFields"])
    if isinstance(raw.get("voterFields"), dict):
        base["voterFields"] = _pick_known_field_flags(raw["voterFields"], base["voterFields"])
    if "enableVoterSearch" in raw:
        base["enableVoterSearch"] = bool(raw["enableVoterSearch"])
    if "manualEntryWhenApiEmpty" in raw:
        base["manualEntryWhenApiEmpty"] = bool(raw["manualEntryWhenApiEmpty"])
    return base


def parse_form_config_json(value: str | None) -> dict:
    if not value:
        return deepcopy(DEFAULT_FORM_CONFIG)
    try:
        return normalize_form_config(json.loads(value))
    except json.JSONDecodeError:
        return deepcopy(DEFAULT_FORM_CONFIG)


def dump_form_config_json(config: dict) -> str:
    return json.dumps(normalize_form_config(config), separators=(",", ":"))


def resolve_scoped_config(
    global_cfg: dict | None,
    assembly_cfg: dict | None,
    ward_cfg: dict | None,
) -> dict:
    """Fallback chain: ward → assembly → global → defaults (not a deep merge)."""
    if ward_cfg is not None:
        return normalize_form_config(ward_cfg)
    if assembly_cfg is not None:
        return normalize_form_config(assembly_cfg)
    if global_cfg is not None:
        return normalize_form_config(global_cfg)
    return normalize_form_config(None)


def config_from_update(payload: dict) -> dict:
    """Build a full config document from a PUT body."""
    raw: dict = {}
    if payload.get("surveyorFields") is not None:
        raw["surveyorFields"] = payload["surveyorFields"]
    if payload.get("voterFields") is not None:
        raw["voterFields"] = payload["voterFields"]
    if payload.get("enableVoterSearch") is not None:
        raw["enableVoterSearch"] = payload["enableVoterSearch"]
    if payload.get("manualEntryWhenApiEmpty") is not None:
        raw["manualEntryWhenApiEmpty"] = payload["manualEntryWhenApiEmpty"]
    return normalize_form_config(raw)
