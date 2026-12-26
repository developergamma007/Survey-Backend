from __future__ import annotations

import bcrypt
import json
import os
import re
from datetime import datetime, timedelta
from typing import List

from fastapi import FastAPI, Depends, File, Header, HTTPException, Query, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from pathlib import Path

from fastapi.responses import FileResponse, Response
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel, field_validator
from sqlalchemy import Column, DateTime, Float, ForeignKey, Integer, String, Text, and_, create_engine, func, or_, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import Session, defer, load_only, relationship, sessionmaker

import auth
import form_config
import s3_storage
from config import DATABASE_URL, MAX_AUDIO_UPLOAD_BYTES
from fix_booths import migrate as run_migration
from pulse_sync_migrations import run_pulse_sync_migrations

_MOBILE_DIGITS_RE = re.compile(r"^\d{10}$")


def _normalize_mobile(value: str) -> str:
    digits = re.sub(r"\D", "", value or "")
    if not digits:
        return ""
    if not _MOBILE_DIGITS_RE.match(digits):
        raise ValueError("Mobile number must be exactly 10 digits")
    return digits

engine = create_engine(DATABASE_URL, echo=False, future=True)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()

_DB_COLUMN_EXISTS: dict[tuple[str, str], bool] = {}
_DB_COLUMN_DATA_TYPE: dict[tuple[str, str], str | None] = {}


def _db_has_column(table_name: str, column_name: str) -> bool:
    """Check public/catalog tables for optional columns (cached)."""
    key = (table_name, column_name)
    if key in _DB_COLUMN_EXISTS:
        return _DB_COLUMN_EXISTS[key]
    db = SessionLocal()
    try:
        row = db.execute(
            text(
                """
                SELECT 1
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = :table_name
                  AND column_name = :column_name
                LIMIT 1
                """
            ),
            {"table_name": table_name, "column_name": column_name},
        ).first()
        exists = row is not None
    except Exception:
        exists = False
    finally:
        db.close()
    _DB_COLUMN_EXISTS[key] = exists
    return exists


def _invalidate_db_column_cache(table_name: str, column_name: str) -> None:
    _DB_COLUMN_EXISTS.pop((table_name, column_name), None)
    _DB_COLUMN_DATA_TYPE.pop((table_name, column_name), None)


def _db_column_data_type(table_name: str, column_name: str) -> str | None:
    """Postgres information_schema data_type (e.g. boolean, integer), cached."""
    key = (table_name, column_name)
    if key in _DB_COLUMN_DATA_TYPE:
        return _DB_COLUMN_DATA_TYPE[key]
    if not _db_has_column(table_name, column_name):
        _DB_COLUMN_DATA_TYPE[key] = None
        return None
    db = SessionLocal()
    try:
        row = db.execute(
            text(
                """
                SELECT data_type
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = :table_name
                  AND column_name = :column_name
                LIMIT 1
                """
            ),
            {"table_name": table_name, "column_name": column_name},
        ).first()
        data_type = (row[0] or "").lower() if row else None
    except Exception:
        data_type = None
    finally:
        db.close()
    _DB_COLUMN_DATA_TYPE[key] = data_type
    return data_type


def _catalog_is_active_db_value(table_name: str, active: bool):
    """Postgres boolean is_active on prod; integer on some legacy DBs."""
    data_type = _db_column_data_type(table_name, "is_active")
    if data_type in {"integer", "smallint", "bigint"}:
        return 1 if active else 0
    return active


def _catalog_row_is_active(raw: object) -> bool:
    if raw is None:
        return True
    if raw is True:
        return True
    if raw is False:
        return False
    if isinstance(raw, int):
        return raw != 0
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in {"0", "false", "f", "no", "n"}:
            return False
        if s in {"", "1", "t", "true", "yes", "y"}:
            return True
        return bool(s)
    return bool(raw)


def _set_catalog_row_active(
    db: Session,
    table_name: str,
    pk_column: str,
    pk_value: int,
    *,
    active: bool,
) -> None:
    if not _db_has_column(table_name, "is_active"):
        return
    db.execute(
        text(f"UPDATE {table_name} SET is_active = :active_val WHERE {pk_column} = :pk_val"),
        {"active_val": _catalog_is_active_db_value(table_name, active), "pk_val": pk_value},
    )


def _is_missing_is_active_column(exc: BaseException) -> bool:
    msg = str(getattr(exc, "orig", exc)).lower()
    return "is_active" in msg and ("does not exist" in msg or "undefined column" in msg)


def _warm_catalog_column_cache() -> None:
    for table, cols in (
        ("assembly", ("assembly_name_local", "is_active")),
        ("wards", ("ward_name_local", "is_active", "form_link_enabled")),
        ("booths", ("booth_add_local", "is_active")),
    ):
        for col in cols:
            _db_has_column(table, col)


def _filter_active_catalog_rows(query, model, table_name: str):
    if not _db_has_column(table_name, "is_active"):
        return query
    if not hasattr(model, "is_active"):
        return query
    # Production DB uses BOOLEAN is_active; avoid integer comparisons (is_active = 1).
    return query.filter(or_(model.is_active.is_(None), model.is_active.is_(True)))


def _run_catalog_list_query(table_name: str, build_query, sql_fallback, to_out):
    """List catalog rows; fall back to raw SQL if the ORM query fails."""
    db: Session = SessionLocal()
    try:
        try:
            rows = build_query(db).all()
            return [to_out(row) for row in rows]
        except ProgrammingError as exc:
            db.rollback()
            if _is_missing_is_active_column(exc):
                _invalidate_db_column_cache(table_name, "is_active")
                try:
                    rows = build_query(db).all()
                    return [to_out(row) for row in rows]
                except ProgrammingError as exc2:
                    db.rollback()
                    exc = exc2
            print(f"[catalog] ORM list failed for {table_name}: {exc}")
            return sql_fallback(db)
        except Exception as exc:
            db.rollback()
            print(f"[catalog] list failed for {table_name}: {exc}")
            return sql_fallback(db)
    finally:
        db.close()


def _assembly_read_options():
    cols = [Assembly.assembly_no, Assembly.assembly_name_en]
    if _db_has_column("assembly", "assembly_name_local"):
        cols.append(Assembly.assembly_name_local)
    return load_only(*cols)


def _ward_read_options():
    cols = [Ward.id, Ward.ward_name_en, Ward.assembly_no]
    if _db_has_column("wards", "ward_name_local"):
        cols.append(Ward.ward_name_local)
    return load_only(*cols)


def _booth_read_options():
    cols = [Booth.id, Booth.ward_id, Booth.booth_no, Booth.booth_add_en]
    if _db_has_column("booths", "booth_add_local"):
        cols.append(Booth.booth_add_local)
    return load_only(*cols)


def _assembly_to_out(row: Assembly) -> AssemblyOut:
    local = row.assembly_name_local if _db_has_column("assembly", "assembly_name_local") else None
    return AssemblyOut(
        assembly_no=row.assembly_no,
        assembly_name_en=row.assembly_name_en,
        assembly_name_local=local,
    )


def _ward_to_out(row: Ward) -> WardOut:
    local = row.ward_name_local if _db_has_column("wards", "ward_name_local") else None
    return WardOut(
        id=row.id,
        ward_name_en=row.ward_name_en,
        ward_name_local=local,
        assembly_no=row.assembly_no,
    )


def _booth_to_out(row: Booth) -> BoothOut:
    local = row.booth_add_local if _db_has_column("booths", "booth_add_local") else None
    return BoothOut(
        id=row.id,
        ward_id=row.ward_id,
        booth_no=row.booth_no,
        booth_add_en=row.booth_add_en,
        booth_add_local=local,
    )


def _sql_active_clause(table_name: str) -> str:
    if not _db_has_column(table_name, "is_active"):
        return ""
    # Postgres-safe for BOOLEAN or INTEGER is_active (avoid `integer = TRUE` operator error).
    return " AND (is_active IS NULL OR COALESCE(is_active::int, 1) = 1)"


def _sql_list_assemblies(db: Session, *, include_inactive: bool = False) -> list[AssemblyOut]:
    local_sel = ", assembly_name_local" if _db_has_column("assembly", "assembly_name_local") else ""
    active_sel = ", is_active" if _db_has_column("assembly", "is_active") else ""
    active_clause = "" if include_inactive else _sql_active_clause("assembly")
    rows = db.execute(
        text(
            f"""
            SELECT assembly_no, assembly_name_en{local_sel}{active_sel}
            FROM assembly
            WHERE assembly_name_en IS NOT NULL{active_clause}
            ORDER BY assembly_name_en
            """
        )
    ).mappings()
    out: list[AssemblyOut] = []
    for row in rows:
        is_active = None
        if active_sel:
            raw = row.get("is_active")
            is_active = raw in (None, True, 1, "1", "t", "true")
        out.append(
            AssemblyOut(
                assembly_no=int(row["assembly_no"]),
                assembly_name_en=row["assembly_name_en"],
                assembly_name_local=row.get("assembly_name_local") if local_sel else None,
                is_active=is_active,
            )
        )
    return out


def _sql_list_wards(
    db: Session,
    assembly_no: int | None = None,
    *,
    include_inactive: bool = False,
) -> list[WardOut]:
    local_sel = ", ward_name_local" if _db_has_column("wards", "ward_name_local") else ""
    active_sel = ", is_active" if _db_has_column("wards", "is_active") else ""
    link_sel = ", form_link_enabled" if _db_has_column("wards", "form_link_enabled") else ""
    active_clause = "" if include_inactive else _sql_active_clause("wards")
    extra = ""
    params: dict = {}
    if assembly_no is not None:
        extra = " AND assembly_no = :assembly_no"
        params["assembly_no"] = assembly_no
    rows = db.execute(
        text(
            f"""
            SELECT id, ward_name_en, assembly_no{local_sel}{active_sel}{link_sel}
            FROM wards
            WHERE ward_name_en IS NOT NULL{active_clause}{extra}
            ORDER BY ward_name_en
            """
        ),
        params,
    ).mappings()
    out: list[WardOut] = []
    for row in rows:
        asm = row["assembly_no"]
        is_active = None
        if active_sel:
            raw = row.get("is_active")
            is_active = raw in (None, True, 1, "1", "t", "true")
        form_link_enabled = True
        if link_sel:
            form_link_enabled = _catalog_row_is_active(row.get("form_link_enabled"))
        out.append(
            WardOut(
                id=int(row["id"]),
                ward_name_en=row["ward_name_en"],
                ward_name_local=row.get("ward_name_local") if local_sel else None,
                assembly_no=int(asm) if asm is not None else None,
                is_active=is_active,
                form_link_enabled=form_link_enabled,
            )
        )
    return out


def _count_responses_for_ward_name(db: Session, ward_name: str) -> int:
    clean = (ward_name or "").strip()
    if not clean:
        return 0
    return (
        db.query(SurveyResponse)
        .filter(func.trim(SurveyResponse.gba_ward) == clean)
        .count()
    )


def _orphan_responses_for_ward_name(db: Session, ward_name: str) -> int:
    clean = (ward_name or "").strip()
    if not clean:
        return 0
    q = db.query(SurveyResponse).filter(func.trim(SurveyResponse.gba_ward) == clean)
    count = q.count()
    if count:
        q.update(
            {SurveyResponse.gba_ward: None, SurveyResponse.assembly: None},
            synchronize_session=False,
        )
    return count


def _count_responses_for_assembly(db: Session, assembly_no: int) -> int:
    row = db.query(Assembly).filter(Assembly.assembly_no == assembly_no).first()
    if not row:
        return 0
    asm_name = (row.assembly_name_en or "").strip()
    ward_names = [
        (w.ward_name_en or "").strip()
        for w in db.query(Ward).filter(Ward.assembly_no == assembly_no).all()
        if (w.ward_name_en or "").strip()
    ]
    filters = []
    if asm_name:
        filters.append(func.trim(SurveyResponse.assembly) == asm_name)
    if ward_names:
        filters.append(SurveyResponse.gba_ward.in_(ward_names))
    if not filters:
        return 0
    return db.query(SurveyResponse).filter(or_(*filters)).count()


def _orphan_responses_for_assembly(db: Session, assembly_no: int) -> int:
    row = db.query(Assembly).filter(Assembly.assembly_no == assembly_no).first()
    if not row:
        return 0
    asm_name = (row.assembly_name_en or "").strip()
    ward_names = [
        (w.ward_name_en or "").strip()
        for w in db.query(Ward).filter(Ward.assembly_no == assembly_no).all()
        if (w.ward_name_en or "").strip()
    ]
    filters = []
    if asm_name:
        filters.append(func.trim(SurveyResponse.assembly) == asm_name)
    if ward_names:
        filters.append(SurveyResponse.gba_ward.in_(ward_names))
    if not filters:
        return 0
    q = db.query(SurveyResponse).filter(or_(*filters))
    count = q.count()
    if count:
        q.update(
            {SurveyResponse.gba_ward: None, SurveyResponse.assembly: None},
            synchronize_session=False,
        )
    return count


def _sql_list_booths(db: Session, ward_id: int | None = None) -> list[BoothOut]:
    local_sel = ", booth_add_local" if _db_has_column("booths", "booth_add_local") else ""
    extra = ""
    params: dict = {}
    if ward_id:
        extra = " AND ward_id = :ward_id"
        params["ward_id"] = ward_id
    rows = db.execute(
        text(
            f"""
            SELECT id, ward_id, booth_no, booth_add_en{local_sel}
            FROM booths
            WHERE booth_no IS NOT NULL{_sql_active_clause("booths")}{extra}
            """
        ),
        params,
    ).mappings()
    out: list[BoothOut] = []
    for row in rows:
        if row["ward_id"] is None:
            continue
        out.append(
            BoothOut(
                id=int(row["id"]),
                ward_id=int(row["ward_id"]),
                booth_no=row["booth_no"] or "",
                booth_add_en=row["booth_add_en"] or "",
                booth_add_local=row.get("booth_add_local") if local_sel else None,
            )
        )
    return out


class SurveyResponse(Base):
    __tablename__ = "survey_responses"
    __table_args__ = {"schema": "survey"}

    id = Column(Integer, primary_key=True, index=True)
    assembly = Column(Text, nullable=True)
    gba_ward = Column(Text, nullable=True)
    polling_station_name = Column(Text, nullable=True)
    polling_station_number = Column(String(100), nullable=True)
    surveyor_name = Column(Text, nullable=True)
    surveyor_mobile = Column(String(100), nullable=True)

    interviewer_name = Column(Text, nullable=True)
    interviewer_age = Column(String(50), nullable=True)
    interviewer_gender = Column(String(100), nullable=True)
    interviewer_caste = Column(Text, nullable=True)
    interviewer_community = Column(Text, nullable=True)
    interviewer_mobile = Column(String(100), nullable=True)
    interviewer_education = Column(Text, nullable=True)
    interviewer_work = Column(Text, nullable=True)

    q1 = Column(Text, nullable=True)
    q2 = Column(Text, nullable=True)
    q3 = Column(Text, nullable=True)
    q4 = Column(Text, nullable=True)

    candidate_priority1 = Column(Text, nullable=True)
    candidate_priority2 = Column(Text, nullable=True)
    candidate_priority3 = Column(Text, nullable=True)
    candidate_priority4 = Column(Text, nullable=True)
    candidate_priority5 = Column(Text, nullable=True)

    latitude = Column(Float, nullable=True)
    longitude = Column(Float, nullable=True)

    audio_base64 = Column(Text, nullable=True)
    audio_url = Column(Text, nullable=True)  # S3 object key
    dynamic_answers = Column(Text, nullable=True)  # Store as JSON string

    review_status = Column(String(32), default="pending", nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    reviewed_by = Column(String(255), nullable=True)
    deleted_at = Column(DateTime, nullable=True)
    deleted_by = Column(String(255), nullable=True)
    client_submission_id = Column(String(64), nullable=True, index=True)

    created_at = Column(DateTime, default=datetime.utcnow)


class Assembly(Base):
    __tablename__ = "assembly"

    assembly_no = Column(Integer, primary_key=True, index=True)
    assembly_name_en = Column(Text, nullable=True)
    assembly_name_local = Column(Text, nullable=True)


class Ward(Base):
    __tablename__ = "wards"

    id = Column(Integer, primary_key=True, index=True)
    ward_code = Column(String(100), unique=True, index=True, nullable=True)
    ward_name_en = Column(Text, unique=True, index=True)
    ward_name_local = Column(Text, nullable=True)
    assembly_no = Column(Integer, nullable=True, index=True)

    questions = relationship(
        "Question",
        back_populates="ward",
        cascade="all, delete-orphan",
        foreign_keys="Question.ward_id",
        primaryjoin="Ward.id == Question.ward_id",
        order_by="Question.sort_order, Question.id",
    )


class Question(Base):
    __tablename__ = "survey_questions"
    __table_args__ = {"schema": "survey"}

    id = Column(Integer, primary_key=True, index=True)
    ward_id = Column(Integer, ForeignKey("wards.id"))
    text = Column(Text)
    options = Column(Text)  # Store as comma-separated or JSON string
    sort_order = Column(Integer, nullable=True)

    ward = relationship(
        "Ward",
        back_populates="questions",
        foreign_keys=[ward_id],
    )


class Booth(Base):
    __tablename__ = "booths"

    id = Column(Integer, primary_key=True, index=True)
    ward_id = Column(Integer, ForeignKey("wards.id"))
    booth_no = Column(String(100), index=True)
    booth_add_en = Column(Text)
    booth_add_local = Column(Text, nullable=True)

    ward = relationship("Ward")


class SurveyFormConfigRow(Base):
    __tablename__ = "survey_form_config"
    __table_args__ = {"schema": "survey"}

    id = Column(Integer, primary_key=True)
    config_json = Column(Text, nullable=False)


class SurveyFormConfigScope(Base):
    """Per-assembly or per-ward form field visibility (overrides global config)."""

    __tablename__ = "survey_form_config_scope"
    __table_args__ = {"schema": "survey"}

    id = Column(Integer, primary_key=True, autoincrement=True)
    assembly_no = Column(Integer, nullable=True, index=True)
    ward_id = Column(Integer, nullable=True, index=True)
    config_json = Column(Text, nullable=False)


class Voter(Base):
    """Maps to public.voters — production table has no numeric id column."""

    __tablename__ = "voters"

    epic = Column(Text, primary_key=True)
    ward_code = Column(Text)
    house = Column(Text)
    name_en = Column(Text)
    name_kannada = Column(Text)
    gender = Column(Text)
    rel_eng = Column(Text)
    rel_kannada = Column(Text)
    rel_type = Column(Text)


class SurveyCreate(BaseModel):
    assembly: str
    gbaWard: str
    pollingStationName: str
    pollingStationNumber: str
    surveyorName: str
    surveyorMobile: str

    interviewerName: str
    interviewerAge: str
    interviewerGender: str
    interviewerCaste: str
    interviewerCommunity: str
    interviewerMobile: str
    interviewerEducation: str
    interviewerWork: str

    q1: str
    q2: str
    q3: str
    q4: str

    candidatePriority1: str | None = None
    candidatePriority2: str | None = None
    candidatePriority3: str | None = None
    candidatePriority4: str | None = None
    candidatePriority5: str | None = None

    latitude: float | None = None
    longitude: float | None = None

    audio_base64: str | None = None
    audioKey: str | None = None
    dynamicAnswers: str | None = None
    clientSubmissionId: str | None = None

    @field_validator("surveyorMobile", "interviewerMobile", mode="before")
    @classmethod
    def validate_mobile_fields(cls, value):
        if value is None:
            return ""
        return _normalize_mobile(str(value))


class QuestionCreate(BaseModel):
    text: str
    options: str


class AssemblyCreate(BaseModel):
    assembly_no: int
    assembly_name_en: str
    assembly_name_local: str | None = None


class WardCreate(BaseModel):
    ward_name_en: str
    assembly_no: int | None = None


class BoothCreate(BaseModel):
    ward_id: int
    booth_no: str
    booth_add_en: str
    booth_add_local: str | None = None


class QuestionOut(BaseModel):
    id: int
    text: str
    options: str
    sort_order: int | None = None

    class Config:
        from_attributes = True


class AssemblyOut(BaseModel):
    assembly_no: int
    assembly_name_en: str | None = None
    assembly_name_local: str | None = None
    is_active: bool | None = None

    class Config:
        from_attributes = True


class WardOut(BaseModel):
    id: int
    ward_name_en: str | None = None
    ward_name_local: str | None = None
    assembly_no: int | None = None
    is_active: bool | None = None
    form_link_enabled: bool | None = None

    class Config:
        from_attributes = True


class FormLinkUpdate(BaseModel):
    enabled: bool


class DeactivatePreviewOut(BaseModel):
    response_count: int
    label: str


class VoterSearch(BaseModel):
    name_en: str
    epic: str | None = None
    house: str | None = None
    name_kannada: str | None = None
    gender: str | None = None
    age: str | None = None
    mobile: str | None = None
    rel_eng: str | None = None
    rel_kannada: str | None = None
    rel_type: str | None = None
    ward_code: str | None = None
    address_en: str | None = None
    address_local: str | None = None
    sl: str | None = None
    booth_no: str | None = None
    caste: str | None = None
    religion: str | None = None
    education: str | None = None

    class Config:
        from_attributes = True


_VOTER_SEARCH_FIELDS = (
    "name_en",
    "epic",
    "house",
    "name_kannada",
    "gender",
    "age",
    "mobile",
    "rel_eng",
    "rel_kannada",
    "rel_type",
    "ward_code",
    "address_en",
    "address_local",
    "sl",
    "sl_no",
    "booth_no",
    "booth",
    "caste",
    "religion",
    "education",
)


def _voter_table_columns(db: Session) -> set[str]:
    rows = db.execute(
        text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'voters'"
        )
    ).scalars().all()
    return set(rows)


class BoothOut(BaseModel):
    id: int
    ward_id: int
    booth_no: str
    booth_add_en: str
    booth_add_local: str | None

    class Config:
        from_attributes = True


class SurveyOut(BaseModel):
    id: int
    created_at: datetime

    class Config:
        from_attributes = True


class SurveyListRead(BaseModel):
    id: int
    assembly: str | None
    gba_ward: str | None
    polling_station_name: str | None
    polling_station_number: str | None
    surveyor_name: str | None
    surveyor_mobile: str | None
    interviewer_name: str | None
    interviewer_age: str | None
    interviewer_gender: str | None
    interviewer_caste: str | None
    interviewer_community: str | None
    interviewer_mobile: str | None
    interviewer_education: str | None
    interviewer_work: str | None
    q1: str | None
    q2: str | None
    q3: str | None
    q4: str | None
    candidate_priority1: str | None
    candidate_priority2: str | None
    candidate_priority3: str | None
    candidate_priority4: str | None
    candidate_priority5: str | None
    latitude: float | None
    longitude: float | None
    audio_url: str | None = None
    has_audio: bool = False
    audio_link: str | None = None
    dynamic_answers: str | None
    review_status: str | None = "pending"
    created_at: datetime

    class Config:
        from_attributes = True


class PaginatedSurveyListOut(BaseModel):
    items: List[SurveyListRead]
    total: int
    limit: int
    offset: int
    scoped_total: int
    unassigned_assembly_count: int = 0
    unassigned_ward_count: int = 0


class ColumnValuesOut(BaseModel):
    items: List[str]
    total: int
    limit: int
    offset: int


class VolunteerAnalysisRowOut(BaseModel):
    id: str
    name: str
    mobile: str = ""
    assembly: str = ""
    ward: str = ""
    boothLabel: str = ""
    surveyorList: str = ""
    responses: int = 0
    surveyors: int = 0
    gpsTagged: int = 0
    male: int = 0
    female: int = 0
    other: int = 0
    latest: str | None = None
    latestDisplay: str = ""


class PaginatedVolunteerAnalysisOut(BaseModel):
    items: List[VolunteerAnalysisRowOut]
    total: int
    limit: int
    offset: int


class AudioPlaybackOut(BaseModel):
    url: str
    source: str


class AudioUploadOut(BaseModel):
    audioKey: str


class FormConfigOut(BaseModel):
    surveyorFields: dict[str, bool]
    voterFields: dict[str, bool]
    enableVoterSearch: bool
    manualEntryWhenApiEmpty: bool
    # Where GET /api/survey-form-config values came from: ward | assembly | global | defaults
    resolvedFrom: str | None = None


class SurveyBootstrapOut(BaseModel):
    """Ward-linked survey: one round trip for scope, booths, form config, and questions."""

    ward: WardOut | None = None
    assembly: AssemblyOut | None = None
    booths: list[BoothOut] = []
    form_config: FormConfigOut
    questions: list[QuestionOut] = []


class FormConfigUpdate(BaseModel):
    surveyorFields: dict[str, bool] | None = None
    voterFields: dict[str, bool] | None = None
    enableVoterSearch: bool | None = None
    manualEntryWhenApiEmpty: bool | None = None
    # Admin PUT: scope in body so proxies cannot drop query params (ward vs assembly vs global).
    scope_assembly_no: int | None = None
    scope_ward_id: int | None = None


def init_db() -> None:
    Base.metadata.create_all(bind=engine)


app = FastAPI()

app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _db_startup_enabled() -> bool:
    return os.getenv("RUN_DB_MIGRATIONS", "true").lower() not in ("0", "false", "no")


def _ensure_audio_url_column() -> None:
    """Idempotent schema patch — safe even when RUN_DB_MIGRATIONS=false."""
    try:
        with engine.begin() as conn:
            conn.execute(
                text("ALTER TABLE survey.survey_responses ADD COLUMN IF NOT EXISTS audio_url TEXT;")
            )
    except Exception as e:
        print(f"Warning: Could not ensure audio_url column: {e}")


def _ensure_survey_user_profile_columns() -> None:
    try:
        with engine.begin() as conn:
            conn.execute(
                text("ALTER TABLE survey.survey_users ADD COLUMN IF NOT EXISTS display_name VARCHAR(255);")
            )
            conn.execute(
                text("ALTER TABLE survey.survey_users ADD COLUMN IF NOT EXISTS mobile VARCHAR(32);")
            )
            conn.execute(
                text(
                    "ALTER TABLE survey.survey_users ADD COLUMN IF NOT EXISTS is_responses_admin BOOLEAN DEFAULT FALSE;"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE survey.survey_users ADD COLUMN IF NOT EXISTS assembly_scope_no INTEGER;"
                )
            )
    except Exception as e:
        print(f"Warning: Could not ensure survey_users profile columns: {e}")


def _ensure_form_config_table() -> None:
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS survey.survey_form_config (
                        id INTEGER PRIMARY KEY,
                        config_json TEXT NOT NULL
                    );
                    """
                )
            )
            row = conn.execute(text("SELECT id FROM survey.survey_form_config WHERE id = 1")).first()
            if not row:
                conn.execute(
                    text("INSERT INTO survey.survey_form_config (id, config_json) VALUES (1, :cfg)"),
                    {"cfg": form_config.dump_form_config_json(form_config.DEFAULT_FORM_CONFIG)},
                )
    except Exception as e:
        print(f"Warning: Could not ensure survey_form_config table: {e}")


def _load_global_form_config(db: Session) -> dict:
    row = db.query(SurveyFormConfigRow).filter(SurveyFormConfigRow.id == 1).first()
    if not row:
        return form_config.normalize_form_config(None)
    return form_config.parse_form_config_json(row.config_json)


def _load_assembly_form_config(db: Session, assembly_no: int) -> dict | None:
    row = (
        db.query(SurveyFormConfigScope)
        .filter(
            SurveyFormConfigScope.assembly_no == assembly_no,
            SurveyFormConfigScope.ward_id.is_(None),
        )
        .first()
    )
    if not row:
        return None
    return form_config.parse_form_config_json(row.config_json)


def _load_ward_form_config(db: Session, ward_id: int) -> dict | None:
    row = (
        db.query(SurveyFormConfigScope)
        .filter(SurveyFormConfigScope.ward_id == ward_id)
        .first()
    )
    if not row:
        return None
    return form_config.parse_form_config_json(row.config_json)


def _resolve_form_config(
    db: Session,
    assembly_no: int | None = None,
    ward_id: int | None = None,
) -> dict:
    resolved_assembly = assembly_no
    if ward_id is not None:
        ward = db.query(Ward).filter(Ward.id == ward_id).first()
        if ward and ward.assembly_no is not None:
            resolved_assembly = ward.assembly_no

    global_cfg = _load_global_form_config(db)
    assembly_cfg = (
        _load_assembly_form_config(db, resolved_assembly)
        if resolved_assembly is not None
        else None
    )
    ward_cfg = _load_ward_form_config(db, ward_id) if ward_id is not None else None

    return form_config.resolve_scoped_config(global_cfg, assembly_cfg, ward_cfg)


def _resolve_assembly_label(
    db: Session,
    assembly: str | None,
    ward_name: str | None,
    dynamic_answers: str | None,
) -> str:
    """Fill assembly on submit when clients send ward but omit assembly (common on older app builds)."""
    asm = (assembly or "").strip()
    if asm:
        return asm

    if dynamic_answers:
        try:
            parsed = json.loads(dynamic_answers)
            if isinstance(parsed, dict):
                for key in ("voter_of_constituency", "voterOfConstituency"):
                    val = parsed.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
        except json.JSONDecodeError:
            pass

    ward = (ward_name or "").strip()
    if ward:
        ward_row = db.query(Ward).filter(Ward.ward_name_en == ward).first()
        if ward_row and ward_row.assembly_no is not None:
            assembly_row = (
                db.query(Assembly).filter(Assembly.assembly_no == ward_row.assembly_no).first()
            )
            if assembly_row and assembly_row.assembly_name_en:
                return assembly_row.assembly_name_en.strip()
            return f"Assembly {ward_row.assembly_no}"

    return ""


def _form_config_resolved_from(
    db: Session,
    assembly_no: int | None = None,
    ward_id: int | None = None,
) -> str:
    resolved_assembly = assembly_no
    if ward_id is not None:
        ward = db.query(Ward).filter(Ward.id == ward_id).first()
        if ward and ward.assembly_no is not None:
            resolved_assembly = ward.assembly_no
        if _load_ward_form_config(db, ward_id) is not None:
            return "ward"
    if resolved_assembly is not None and _load_assembly_form_config(db, resolved_assembly) is not None:
        return "assembly"
    row = db.query(SurveyFormConfigRow).filter(SurveyFormConfigRow.id == 1).first()
    if row and row.config_json:
        return "global"
    return "defaults"


def _save_global_form_config_sql(serialized: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO survey.survey_form_config (id, config_json)
                VALUES (1, :cfg)
                ON CONFLICT (id) DO UPDATE SET config_json = EXCLUDED.config_json
                """
            ),
            {"cfg": serialized},
        )


def _save_assembly_form_config_sql(assembly_no: int, serialized: str) -> None:
    with engine.begin() as conn:
        updated = conn.execute(
            text(
                """
                UPDATE survey.survey_form_config_scope
                SET config_json = :cfg
                WHERE assembly_no = :asm AND ward_id IS NULL
                """
            ),
            {"cfg": serialized, "asm": assembly_no},
        ).rowcount
        if not updated:
            conn.execute(
                text(
                    """
                    INSERT INTO survey.survey_form_config_scope (assembly_no, ward_id, config_json)
                    VALUES (:asm, NULL, :cfg)
                    """
                ),
                {"cfg": serialized, "asm": assembly_no},
            )


def _save_ward_form_config_sql(assembly_no: int | None, ward_id: int, serialized: str) -> None:
    with engine.begin() as conn:
        updated = conn.execute(
            text(
                """
                UPDATE survey.survey_form_config_scope
                SET config_json = :cfg, assembly_no = :asm
                WHERE ward_id = :ward
                """
            ),
            {"cfg": serialized, "asm": assembly_no, "ward": ward_id},
        ).rowcount
        if not updated:
            conn.execute(
                text(
                    """
                    INSERT INTO survey.survey_form_config_scope (assembly_no, ward_id, config_json)
                    VALUES (:asm, :ward, :cfg)
                    """
                ),
                {"cfg": serialized, "asm": assembly_no, "ward": ward_id},
            )


def _save_scoped_form_config(
    db: Session,
    config: dict,
    assembly_no: int | None = None,
    ward_id: int | None = None,
) -> dict:
    serialized = form_config.dump_form_config_json(config)

    try:
        return _save_scoped_form_config_orm(db, config, serialized, assembly_no, ward_id)
    except Exception as exc:
        db.rollback()
        print(f"[form-config] ORM save failed, trying SQL fallback: {exc}")
        try:
            if ward_id is not None:
                ward = db.query(Ward).filter(Ward.id == ward_id).first()
                if not ward:
                    raise HTTPException(status_code=404, detail="Ward not found")
                asm_no = assembly_no if assembly_no is not None else ward.assembly_no
                _save_ward_form_config_sql(asm_no, ward_id, serialized)
            elif assembly_no is not None:
                _save_assembly_form_config_sql(assembly_no, serialized)
            else:
                _save_global_form_config_sql(serialized)
            return config
        except HTTPException:
            raise
        except Exception as sql_exc:
            print(f"[form-config] SQL fallback save failed: {sql_exc}")
            raise HTTPException(status_code=500, detail="Could not save form field settings") from sql_exc


def _save_scoped_form_config_orm(
    db: Session,
    config: dict,
    serialized: str,
    assembly_no: int | None = None,
    ward_id: int | None = None,
) -> dict:
    if ward_id is not None:
        ward = db.query(Ward).filter(Ward.id == ward_id).first()
        if not ward:
            raise HTTPException(status_code=404, detail="Ward not found")
        asm_no = assembly_no if assembly_no is not None else ward.assembly_no
        row = (
            db.query(SurveyFormConfigScope)
            .filter(SurveyFormConfigScope.ward_id == ward_id)
            .first()
        )
        if row:
            row.config_json = serialized
            row.assembly_no = asm_no
        else:
            db.add(
                SurveyFormConfigScope(
                    assembly_no=asm_no,
                    ward_id=ward_id,
                    config_json=serialized,
                )
            )
        db.commit()
        return config

    if assembly_no is not None:
        row = (
            db.query(SurveyFormConfigScope)
            .filter(
                SurveyFormConfigScope.assembly_no == assembly_no,
                SurveyFormConfigScope.ward_id.is_(None),
            )
            .first()
        )
        if row:
            row.config_json = serialized
        else:
            db.add(
                SurveyFormConfigScope(
                    assembly_no=assembly_no,
                    ward_id=None,
                    config_json=serialized,
                )
            )
        db.commit()
        return config

    row = db.query(SurveyFormConfigRow).filter(SurveyFormConfigRow.id == 1).first()
    if row:
        row.config_json = serialized
    else:
        db.add(SurveyFormConfigRow(id=1, config_json=serialized))
    db.commit()
    return config


def _ensure_form_config_scope_table() -> None:
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS survey.survey_form_config_scope (
                        id SERIAL PRIMARY KEY,
                        assembly_no INTEGER,
                        ward_id INTEGER,
                        config_json TEXT NOT NULL
                    );
                    """
                )
            )
            # Replace legacy non-partial indexes that blocked multiple ward rows per assembly.
            conn.execute(text("DROP INDEX IF EXISTS survey.uq_survey_form_config_assembly"))
            conn.execute(text("DROP INDEX IF EXISTS survey.uq_survey_form_config_ward"))
            conn.execute(
                text(
                    """
                    CREATE UNIQUE INDEX uq_survey_form_config_assembly
                    ON survey.survey_form_config_scope (assembly_no)
                    WHERE ward_id IS NULL AND assembly_no IS NOT NULL;
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE UNIQUE INDEX uq_survey_form_config_ward
                    ON survey.survey_form_config_scope (ward_id)
                    WHERE ward_id IS NOT NULL;
                    """
                )
            )
    except Exception as e:
        print(f"Warning: Could not ensure survey_form_config_scope table: {e}")


@app.on_event("startup")
def on_startup() -> None:
    _ensure_audio_url_column()
    _ensure_survey_user_profile_columns()
    _ensure_form_config_table()
    _ensure_form_config_scope_table()
    run_pulse_sync_migrations()
    _warm_catalog_column_cache()
    if not _db_startup_enabled():
        print("[startup] RUN_DB_MIGRATIONS=false — using existing remote schema (no local migrate/create).")
        return
    try:
        run_migration()
        init_db()
    except Exception as e:
        print(f"Warning: Could not initialize database: {e}")
        print("Application will continue without database, but some endpoints may not work.")


@app.get("/health")
async def health_check():
    return {"status": "ok"}


async def _issue_access_token(
    form_data: OAuth2PasswordRequestForm,
    client: str | None = None,
) -> auth.Token:
    user = auth.authenticate_user(auth.fake_users_db, form_data.username, form_data.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    access_token_expires = timedelta(minutes=auth.access_token_expire_minutes(user.username, client))
    access_token = auth.create_access_token(
        data={"sub": user.username}, expires_delta=access_token_expires
    )
    return {"access_token": access_token, "token_type": "bearer"}


@app.post("/token", response_model=auth.Token)
@app.post("/api/token", response_model=auth.Token)
async def login_for_access_token(
    form_data: OAuth2PasswordRequestForm = Depends(),
    x_survey_client: str | None = Header(default=None, alias="X-Survey-Client"),
):
    return await _issue_access_token(form_data, x_survey_client)


@app.get("/api/me", response_model=auth.UserProfile)
def read_current_user_profile(current_user: auth.User = Depends(auth.get_current_user)):
    profile = auth.get_user_profile(current_user.username)
    if not profile:
        raise HTTPException(status_code=404, detail="User profile not found")
    if profile.assembly_scope_no is not None:
        db = SessionLocal()
        try:
            asm = (
                db.query(Assembly)
                .options(_assembly_read_options())
                .filter(Assembly.assembly_no == profile.assembly_scope_no)
                .first()
            )
            label = (
                (asm.assembly_name_en or f"Assembly {profile.assembly_scope_no}").strip()
                if asm
                else f"Assembly {profile.assembly_scope_no}"
            )
            profile = profile.model_copy(update={"assembly_scope_name": label})
        finally:
            db.close()
    return profile


def _admin_assembly_scope_no(username: str) -> int | None:
    return auth.get_responses_admin_assembly_scope(username)


def _assert_admin_assembly_scope(username: str, assembly_no: int | None) -> None:
    scope = _admin_assembly_scope_no(username)
    if scope is None:
        return
    if assembly_no is None or assembly_no != scope:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This action is limited to your assigned assembly.",
        )


def _assert_admin_ward_scope(db: Session, username: str, ward_id: int | None) -> None:
    scope = _admin_assembly_scope_no(username)
    if scope is None or ward_id is None:
        return
    ward = db.query(Ward).filter(Ward.id == ward_id).first()
    if not ward or ward.assembly_no != scope:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This ward is outside your assigned assembly.",
        )


def _survey_in_admin_assembly_scope(db: Session, survey: SurveyResponse, scope_no: int) -> bool:
    asm = db.query(Assembly).filter(Assembly.assembly_no == scope_no).first()
    if not asm:
        return False
    target_name = (asm.assembly_name_en or "").strip().lower()
    stored = (survey.assembly or "").strip().lower()
    if stored:
        if stored == target_name:
            return True
        if target_name and target_name in stored:
            return True
        if f"({scope_no})" in stored or stored.endswith(f" {scope_no}"):
            return True

    ward_name = (survey.gba_ward or "").strip()
    if ward_name:
        ward = db.query(Ward).filter(Ward.ward_name_en == ward_name).first()
        if ward and ward.assembly_no == scope_no:
            return True
    return False


def _survey_matches_assembly_scopes(
    survey: SurveyResponse,
    scope_nos: set[int],
    assemblies_by_no: dict[int, Assembly],
    ward_to_assembly_no: dict[str, int],
) -> bool:
    for scope_no in scope_nos:
        asm = assemblies_by_no.get(scope_no)
        if not asm:
            continue
        target_name = (asm.assembly_name_en or "").strip().lower()
        stored = (survey.assembly or "").strip().lower()
        if stored:
            if stored == target_name:
                return True
            if target_name and target_name in stored:
                return True
            if f"({scope_no})" in stored or stored.endswith(f" {scope_no}"):
                return True
        ward_name = (survey.gba_ward or "").strip()
        if ward_name and ward_to_assembly_no.get(ward_name) == scope_no:
            return True
    return False


def _filter_surveys_for_admin(db: Session, surveys: list, username: str) -> list:
    scopes = auth.get_admin_assembly_scope_nos(username)
    if scopes is None:
        return surveys
    if not scopes:
        return []
    scope_set = {int(n) for n in scopes}
    assemblies_by_no = {
        row.assembly_no: row
        for row in (
            db.query(Assembly)
            .options(_assembly_read_options())
            .filter(Assembly.assembly_no.in_(scope_set))
            .all()
        )
    }
    ward_names = list({(s.gba_ward or "").strip() for s in surveys if (s.gba_ward or "").strip()})
    ward_to_assembly_no: dict[str, int] = {}
    if ward_names:
        for ward in (
            db.query(Ward)
            .options(_ward_read_options())
            .filter(Ward.ward_name_en.in_(ward_names))
            .all()
        ):
            if ward.assembly_no is not None:
                ward_to_assembly_no[ward.ward_name_en] = int(ward.assembly_no)
    return [
        survey
        for survey in surveys
        if _survey_matches_assembly_scopes(
            survey, scope_set, assemblies_by_no, ward_to_assembly_no
        )
    ]


class SurveyorLoginIn(BaseModel):
    display_name: str
    mobile: str


@app.post("/api/surveyor/login", response_model=auth.Token)
def surveyor_login(
    payload: SurveyorLoginIn,
    x_survey_client: str | None = Header(default=None, alias="X-Survey-Client"),
):
    if auth.is_blocked_surveyor_identity(payload.display_name, payload.mobile):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Admin credentials cannot be used for field surveyor sign-in",
        )
    user = auth.get_or_create_surveyor(payload.display_name, payload.mobile)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Enter a valid surveyor name and 10-digit number",
        )
    access_token_expires = timedelta(minutes=auth.access_token_expire_minutes(user.username, x_survey_client))
    access_token = auth.create_access_token(
        data={"sub": user.username}, expires_delta=access_token_expires
    )
    return {"access_token": access_token, "token_type": "bearer"}


class SurveyUserListItem(BaseModel):
    id: int
    username: str
    display_name: str
    mobile: str
    created_at: datetime
    disabled: bool


class SurveyAdminListItem(BaseModel):
    id: int
    username: str
    display_name: str
    mobile: str
    created_at: datetime
    disabled: bool
    assembly_no: int | None = None
    assembly_name: str | None = None
    assembly_nos: list[int] = []
    admin_role: str = "assembly_admin"
    is_protected: bool = False


class PaginatedSurveyUserListOut(BaseModel):
    items: List[SurveyUserListItem]
    total: int
    limit: int
    offset: int


class PaginatedSurveyAdminListOut(BaseModel):
    items: List[SurveyAdminListItem]
    total: int
    limit: int
    offset: int


class SurveyAdminCreate(BaseModel):
    username: str
    display_name: str
    mobile: str
    password: str
    assembly_no: int | None = None
    assembly_nos: list[int] | None = None
    admin_role: str = "assembly_admin"


class SurveyAdminPatch(BaseModel):
    disabled: bool | None = None
    assembly_no: int | None = None
    assembly_nos: list[int] | None = None
    admin_role: str | None = None
    display_name: str | None = None
    mobile: str | None = None
    username: str | None = None
    password: str | None = None


class SurveyUserPatch(BaseModel):
    disabled: bool | None = None


class SurveyorEntryCountOut(BaseModel):
    entry_count: int


class SurveyorBoothEntryRow(BaseModel):
    sno: int
    booth_no: str
    booth_name: str
    entries: int
    last_entry_at: datetime | None = None


class SurveyorEntrySummaryOut(BaseModel):
    total: int
    rows: List[SurveyorBoothEntryRow]


class ResponseReviewPatch(BaseModel):
    review_status: str


class ResponseBulkDeleteIn(BaseModel):
    ids: list[int]


class ResponseReviewBulkIn(BaseModel):
    ids: list[int]
    review_status: str


class BoothImportOut(BaseModel):
    inserted: int
    updated: int
    deactivated: int
    errors: list[str]


def _is_hidden_survey_user_list_row(username: str, display_name: str) -> bool:
    uname = (username or "").lower()
    dname = (display_name or "").lower()
    if dname == "admin@iswot.io":
        return True
    if "admin_iswot" in uname:
        return True
    if uname.startswith("surveyor_admin"):
        return True
    return False


@app.get("/api/survey-users", response_model=PaginatedSurveyUserListOut)
def list_survey_users(
    current_user: auth.User = Depends(auth.require_responses_admin),
    limit: int = Query(50, ge=0, le=500),
    offset: int = Query(0, ge=0),
    all_records: bool = Query(False, alias="all"),
    q: str = Query(""),
    sort: str = Query("newest"),
):
    db = auth.AuthSessionLocal()
    try:
        rows = (
            db.query(auth.SurveyUser)
            .order_by(auth.SurveyUser.created_at.desc())
            .all()
        )
        result: List[SurveyUserListItem] = []
        for row in rows:
            if not auth.is_listable_surveyor_user(row.username, row.display_name, row.mobile):
                continue
            display_name = auth.normalize_name(row.display_name or row.username)
            if _is_hidden_survey_user_list_row(row.username, display_name):
                continue
            result.append(
                SurveyUserListItem(
                    id=row.id,
                    username=row.username,
                    display_name=display_name,
                    mobile=auth.normalize_mobile(row.mobile or ""),
                    created_at=row.created_at,
                    disabled=bool(row.disabled),
                )
            )
        query = (q or "").strip().lower()
        if query:
            result = [
                item
                for item in result
                if query in (item.display_name or "").lower()
                or query in (item.username or "").lower()
                or query in (item.mobile or "")
            ]
        sort_key = (sort or "newest").strip().lower()
        if sort_key == "name-asc":
            result.sort(key=lambda u: (u.display_name or u.username).lower())
        elif sort_key == "name-desc":
            result.sort(key=lambda u: (u.display_name or u.username).lower(), reverse=True)
        elif sort_key == "oldest":
            result.sort(key=lambda u: u.created_at)
        else:
            result.sort(key=lambda u: u.created_at, reverse=True)

        total = len(result)
        effective_limit = total if all_records or limit == 0 else limit
        page = result[offset : offset + effective_limit] if effective_limit else []
        return PaginatedSurveyUserListOut(
            items=page,
            total=total,
            limit=effective_limit,
            offset=offset,
        )
    finally:
        db.close()


def _assembly_name_map(db: Session) -> dict[int, str]:
    rows = (
        db.query(Assembly)
        .options(_assembly_read_options())
        .filter(Assembly.assembly_name_en.isnot(None))
        .all()
    )
    return {
        row.assembly_no: (row.assembly_name_en or f"Assembly {row.assembly_no}").strip()
        for row in rows
        if row.assembly_no is not None
    }


def _list_survey_admin_items(db: Session, viewer_username: str) -> List[SurveyAdminListItem]:
    asm_names = _assembly_name_map(db)
    result: List[SurveyAdminListItem] = []
    for key in sorted(auth.platform_admin_usernames()):
        if key in auth.fake_users_db:
            result.append(
                SurveyAdminListItem(
                    id=0,
                    username=key,
                    display_name="Platform admin",
                    mobile="",
                    created_at=datetime.utcnow(),
                    disabled=False,
                    assembly_no=None,
                    assembly_name="All assemblies",
                    is_protected=True,
                )
            )
            break
    rows = (
        db.query(auth.SurveyUser)
        .filter(auth.SurveyUser.is_responses_admin.is_(True))
        .order_by(auth.SurveyUser.created_at.desc())
        .all()
    )
    viewer_scope = _admin_assembly_scope_no(viewer_username)
    for row in rows:
        asm_no = row.assembly_scope_no
        scope_nos = auth.get_admin_assembly_scope_nos(row.username) or (
            [asm_no] if asm_no is not None else []
        )
        if viewer_scope is not None and asm_no != viewer_scope and viewer_scope not in scope_nos:
            continue
        assembly_label = (
            "All assemblies"
            if not scope_nos
            else ", ".join(asm_names.get(n, f"Assembly {n}") for n in scope_nos)
        )
        result.append(
            SurveyAdminListItem(
                id=row.id,
                username=row.username,
                display_name=auth.resolve_display_name(row.username, row.display_name),
                mobile=auth.normalize_mobile(row.mobile or ""),
                created_at=row.created_at,
                disabled=bool(row.disabled),
                assembly_no=asm_no,
                assembly_nos=scope_nos,
                admin_role=(getattr(row, "admin_role", None) or "assembly_admin"),
                assembly_name=assembly_label,
                is_protected=False,
            )
        )
    if viewer_scope is not None:
        result = [item for item in result if not item.is_protected]
    return result


@app.get("/api/survey-admins", response_model=PaginatedSurveyAdminListOut)
def list_survey_admins(
    current_user: auth.User = Depends(auth.require_responses_admin),
    limit: int = Query(50, ge=0, le=500),
    offset: int = Query(0, ge=0),
    all_records: bool = Query(False, alias="all"),
    q: str = Query(""),
    context_assembly: str = Query(""),
    sort: str = Query("latest"),
):
    db = auth.AuthSessionLocal()
    try:
        result = _list_survey_admin_items(db, current_user.username)
        query = (q or "").strip().lower()
        if query:
            result = [
                item
                for item in result
                if query in (item.display_name or "").lower()
                or query in (item.username or "").lower()
                or query in (item.mobile or "")
            ]
        ctx = (context_assembly or "").strip()
        if ctx:
            try:
                ctx_no = int(ctx)
            except ValueError:
                ctx_no = None
            if ctx_no is not None:
                result = [
                    item
                    for item in result
                    if item.is_protected
                    or item.assembly_no == ctx_no
                    or ctx_no in (item.assembly_nos or [])
                ]
        sort_key = (sort or "latest").strip().lower()
        if sort_key == "name-asc":
            result.sort(key=lambda a: (a.display_name or a.username).lower())
        elif sort_key == "name-desc":
            result.sort(key=lambda a: (a.display_name or a.username).lower(), reverse=True)
        elif sort_key == "oldest":
            result.sort(key=lambda a: a.created_at)
        else:
            result.sort(key=lambda a: a.created_at, reverse=True)

        total = len(result)
        effective_limit = total if all_records or limit == 0 else limit
        page = result[offset : offset + effective_limit] if effective_limit else []
        return PaginatedSurveyAdminListOut(
            items=page,
            total=total,
            limit=effective_limit,
            offset=offset,
        )
    finally:
        db.close()


@app.post("/api/survey-admins", response_model=SurveyAdminListItem)
def create_survey_admin(
    payload: SurveyAdminCreate,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    username = payload.username.strip().lower()
    if not username or "@" not in username:
        raise HTTPException(status_code=400, detail="Enter a valid login email.")
    if len(payload.password.strip()) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters.")
    mobile = auth.normalize_mobile(payload.mobile)
    if len(mobile) < 10:
        raise HTTPException(status_code=400, detail="Enter a valid 10-digit mobile number.")
    display_name = auth.normalize_name(payload.display_name)
    if not display_name:
        raise HTTPException(status_code=400, detail="Name is required.")
    if username in auth.fake_users_db:
        raise HTTPException(status_code=400, detail="That login is reserved.")

    viewer_scopes = auth.get_admin_assembly_scope_nos(current_user.username)
    role = (payload.admin_role or "assembly_admin").strip().lower()
    if role not in {"assembly_admin", "field_supervisor"}:
        raise HTTPException(status_code=400, detail="Invalid admin_role")
    assembly_list = payload.assembly_nos or (
        [payload.assembly_no] if payload.assembly_no is not None else []
    )
    assembly_list = sorted({int(n) for n in assembly_list})
    if viewer_scopes is not None:
        assembly_list = [n for n in assembly_list if n in viewer_scopes]
        if not assembly_list and viewer_scopes:
            assembly_list = list(viewer_scopes)
    elif not assembly_list and not auth.is_platform_responses_admin(current_user.username):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Select at least one assembly.",
        )

    db = auth.AuthSessionLocal()
    try:
        if db.query(auth.SurveyUser).filter(auth.SurveyUser.username == username).first():
            raise HTTPException(status_code=400, detail="Login email already exists.")
        for asm_no in assembly_list:
            asm = db.query(Assembly).filter(Assembly.assembly_no == asm_no).first()
            if not asm:
                raise HTTPException(status_code=400, detail=f"Assembly {asm_no} not found.")
        hashed = bcrypt.hashpw(
            payload.password.strip().encode("utf-8"), bcrypt.gensalt()
        ).decode("utf-8")
        row = auth.SurveyUser(
            username=username,
            hashed_password=hashed,
            display_name=display_name,
            mobile=mobile,
            disabled=False,
            is_responses_admin=True,
            assembly_scope_no=assembly_list[0] if len(assembly_list) == 1 else (assembly_list[0] if assembly_list else None),
            admin_role=role,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        if assembly_list:
            auth.set_admin_assembly_scopes(row.id, assembly_list)
        asm_names = _assembly_name_map(db)
        asm_no = row.assembly_scope_no
        return SurveyAdminListItem(
            id=row.id,
            username=row.username,
            display_name=auth.resolve_display_name(row.username, row.display_name),
            mobile=mobile,
            created_at=row.created_at,
            disabled=False,
            assembly_no=asm_no,
            assembly_nos=assembly_list,
            admin_role=role,
            assembly_name=(
                "All assemblies"
                if not assembly_list
                else ", ".join(asm_names.get(n, str(n)) for n in assembly_list)
            ),
            is_protected=False,
        )
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        db.close()


def _viewer_may_manage_admin(viewer_username: str, target: auth.SurveyUser) -> bool:
    viewer_scopes = auth.get_admin_assembly_scope_nos(viewer_username)
    if viewer_scopes is None:
        return True
    target_scopes = auth.get_admin_assembly_scope_nos(target.username) or (
        [int(target.assembly_scope_no)]
        if target.assembly_scope_no is not None
        else []
    )
    if not target_scopes:
        return False
    viewer_set = {int(n) for n in viewer_scopes}
    return any(int(n) in viewer_set for n in target_scopes)


@app.patch("/api/survey-admins/{admin_id}", response_model=SurveyAdminListItem)
def patch_survey_admin(
    admin_id: int,
    payload: SurveyAdminPatch,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    if admin_id <= 0:
        raise HTTPException(status_code=400, detail="This admin account cannot be changed here.")
    db = auth.AuthSessionLocal()
    try:
        row = db.query(auth.SurveyUser).filter(auth.SurveyUser.id == admin_id).first()
        if not row or not row.is_responses_admin:
            raise HTTPException(status_code=404, detail="Admin not found.")
        if not _viewer_may_manage_admin(current_user.username, row):
            raise HTTPException(status_code=404, detail="Admin not found.")
        patch_fields = payload.model_dump(exclude_unset=True)
        viewer_scopes = auth.get_admin_assembly_scope_nos(current_user.username)

        if "display_name" in patch_fields:
            display_name = auth.normalize_name(patch_fields["display_name"] or "")
            if not display_name:
                raise HTTPException(status_code=400, detail="Name is required.")
            row.display_name = display_name

        if "mobile" in patch_fields:
            mobile = auth.normalize_mobile(patch_fields["mobile"] or "")
            if len(mobile) < 10:
                raise HTTPException(status_code=400, detail="Enter a valid 10-digit mobile number.")
            row.mobile = mobile

        if "username" in patch_fields:
            username = str(patch_fields["username"] or "").strip().lower()
            if not username or "@" not in username:
                raise HTTPException(status_code=400, detail="Enter a valid login email.")
            if username in auth.fake_users_db:
                raise HTTPException(status_code=400, detail="That login is reserved.")
            existing = (
                db.query(auth.SurveyUser)
                .filter(auth.SurveyUser.username == username, auth.SurveyUser.id != row.id)
                .first()
            )
            if existing:
                raise HTTPException(status_code=400, detail="Login email already exists.")
            row.username = username

        if "password" in patch_fields:
            pwd = str(patch_fields["password"] or "").strip()
            if pwd:
                if len(pwd) < 6:
                    raise HTTPException(status_code=400, detail="Password must be at least 6 characters.")
                row.hashed_password = bcrypt.hashpw(
                    pwd.encode("utf-8"), bcrypt.gensalt()
                ).decode("utf-8")

        if "admin_role" in patch_fields:
            role = str(patch_fields["admin_role"] or "assembly_admin").strip().lower()
            if role not in {"assembly_admin", "field_supervisor"}:
                raise HTTPException(status_code=400, detail="Invalid admin_role")
            row.admin_role = role

        if "disabled" in patch_fields:
            row.disabled = bool(patch_fields["disabled"])

        assembly_list: list[int] | None = None
        if "assembly_nos" in patch_fields:
            assembly_list = sorted({int(n) for n in (patch_fields["assembly_nos"] or [])})
        elif "assembly_no" in patch_fields:
            asm_no = patch_fields["assembly_no"]
            assembly_list = [int(asm_no)] if asm_no is not None else []

        if assembly_list is not None:
            if viewer_scopes is not None:
                assembly_list = [n for n in assembly_list if n in viewer_scopes]
                if not assembly_list and viewer_scopes:
                    assembly_list = list(viewer_scopes)
            elif not assembly_list and not auth.is_platform_responses_admin(current_user.username):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Select at least one assembly.",
                )
            for asm_no in assembly_list:
                asm = db.query(Assembly).filter(Assembly.assembly_no == asm_no).first()
                if not asm:
                    raise HTTPException(status_code=400, detail=f"Assembly {asm_no} not found.")
            row.assembly_scope_no = (
                assembly_list[0]
                if len(assembly_list) == 1
                else (assembly_list[0] if assembly_list else None)
            )
            if assembly_list:
                db.flush()
                auth.set_admin_assembly_scopes(row.id, assembly_list)
            else:
                auth.set_admin_assembly_scopes(row.id, [])

        if not patch_fields:
            raise HTTPException(status_code=400, detail="No changes provided.")

        db.commit()
        db.refresh(row)
        asm_names = _assembly_name_map(db)
        scope_nos = auth.get_admin_assembly_scope_nos(row.username) or (
            [int(row.assembly_scope_no)] if row.assembly_scope_no is not None else []
        )
        asm_no = row.assembly_scope_no
        role = (getattr(row, "admin_role", None) or "assembly_admin").strip().lower()
        assembly_label = (
            "All assemblies"
            if not scope_nos
            else ", ".join(asm_names.get(n, f"Assembly {n}") for n in scope_nos)
        )
        return SurveyAdminListItem(
            id=row.id,
            username=row.username,
            display_name=auth.resolve_display_name(row.username, row.display_name),
            mobile=auth.normalize_mobile(row.mobile or ""),
            created_at=row.created_at,
            disabled=bool(row.disabled),
            assembly_no=asm_no,
            assembly_nos=scope_nos,
            admin_role=role,
            assembly_name=assembly_label,
            is_protected=False,
        )
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        db.close()


@app.get("/api/my-survey-entry-count", response_model=SurveyorEntryCountOut)
def get_my_survey_entry_count(current_user: auth.User = Depends(auth.get_current_user)):
    """Return only the signed-in field surveyor's completed survey count."""
    profile = auth.get_user_profile(current_user.username)
    if not profile or profile.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Surveyor access required")

    mobile = auth.normalize_mobile(profile.mobile)
    if not mobile:
        return SurveyorEntryCountOut(entry_count=0)

    db: Session = SessionLocal()
    try:
        count = (
            db.query(func.count(SurveyResponse.id))
            .filter(SurveyResponse.surveyor_mobile == mobile)
            .filter(SurveyResponse.deleted_at.is_(None))
            .scalar()
        )
        return SurveyorEntryCountOut(entry_count=int(count or 0))
    finally:
        db.close()


@app.get("/api/my-survey-entry-summary", response_model=SurveyorEntrySummaryOut)
def get_my_survey_entry_summary(current_user: auth.User = Depends(auth.get_current_user)):
    profile = auth.get_user_profile(current_user.username)
    if not profile or profile.is_admin:
        raise HTTPException(status_code=403, detail="Surveyor access required")
    mobile = auth.normalize_mobile(profile.mobile)
    if not mobile:
        return SurveyorEntrySummaryOut(total=0, rows=[])
    db: Session = SessionLocal()
    try:
        rows = (
            db.query(
                SurveyResponse.polling_station_number,
                SurveyResponse.polling_station_name,
                func.count(SurveyResponse.id),
                func.max(SurveyResponse.created_at),
            )
            .filter(SurveyResponse.surveyor_mobile == mobile)
            .filter(SurveyResponse.deleted_at.is_(None))
            .group_by(SurveyResponse.polling_station_number, SurveyResponse.polling_station_name)
            .order_by(func.max(SurveyResponse.created_at).desc())
            .all()
        )
        summary_rows: list[SurveyorBoothEntryRow] = []
        total = 0
        for idx, (booth_no, booth_name, count, last_entry_at) in enumerate(rows, start=1):
            count_int = int(count or 0)
            total += count_int
            summary_rows.append(
                SurveyorBoothEntryRow(
                    sno=idx,
                    booth_no=str(booth_no or "-"),
                    booth_name=str(booth_name or "Unassigned booth"),
                    entries=count_int,
                    last_entry_at=last_entry_at,
                )
            )
        if not summary_rows:
            total = int(
                db.query(func.count(SurveyResponse.id))
                .filter(SurveyResponse.surveyor_mobile == mobile)
                .filter(SurveyResponse.deleted_at.is_(None))
                .scalar()
                or 0
            )
        return SurveyorEntrySummaryOut(total=total, rows=summary_rows)
    finally:
        db.close()


def _assert_can_mutate_responses(username: str) -> None:
    if not auth.can_delete_responses(username):
        raise HTTPException(status_code=403, detail="Not allowed for this admin role.")


def _survey_ids_in_scope(db: Session, username: str, ids: list[int]) -> list[SurveyResponse]:
    surveys = db.query(SurveyResponse).filter(SurveyResponse.id.in_(ids)).all()
    scopes = auth.get_admin_assembly_scope_nos(username)
    if scopes is None:
        return surveys
    allowed = _filter_surveys_for_admin(db, surveys, username)
    return allowed


@app.delete("/api/responses")
def delete_responses_bulk(
    payload: ResponseBulkDeleteIn,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    _assert_can_mutate_responses(current_user.username)
    if len(payload.ids) > 1 and not auth.is_platform_responses_admin(current_user.username):
        raise HTTPException(status_code=403, detail="Bulk delete is limited to the platform admin account.")
    if not payload.ids:
        return {"deleted": 0}
    db: Session = SessionLocal()
    try:
        allowed = _survey_ids_in_scope(db, current_user.username, payload.ids)
        allowed_ids = [s.id for s in allowed]
        if not allowed_ids:
            return {"deleted": 0}
        now = datetime.utcnow()
        deleted = 0
        for survey in allowed:
            if getattr(survey, "deleted_at", None) is not None:
                continue
            survey.deleted_at = now
            survey.deleted_by = current_user.username
            deleted += 1
        db.commit()
        return {"deleted": deleted}
    finally:
        db.close()


@app.post("/api/responses/restore")
def restore_responses(
    payload: ResponseBulkDeleteIn,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    _assert_can_mutate_responses(current_user.username)
    if not payload.ids:
        return {"restored": 0}
    db: Session = SessionLocal()
    try:
        allowed = _survey_ids_in_scope(db, current_user.username, payload.ids)
        restored = 0
        for survey in allowed:
            if getattr(survey, "deleted_at", None) is None:
                continue
            survey.deleted_at = None
            survey.deleted_by = None
            restored += 1
        db.commit()
        return {"restored": restored}
    finally:
        db.close()


@app.patch("/api/responses/{survey_id}/review", response_model=SurveyListRead)
def patch_response_review(
    survey_id: int,
    payload: ResponseReviewPatch,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    _assert_can_mutate_responses(current_user.username)
    status_val = payload.review_status.strip().lower()
    if status_val not in {"pending", "approved", "rejected"}:
        raise HTTPException(status_code=400, detail="Invalid review_status")
    db: Session = SessionLocal()
    try:
        survey = db.query(SurveyResponse).filter(SurveyResponse.id == survey_id).first()
        if not survey:
            raise HTTPException(status_code=404, detail="Survey not found")
        allowed = _survey_ids_in_scope(db, current_user.username, [survey_id])
        if not allowed:
            raise HTTPException(status_code=404, detail="Survey not found")
        survey.review_status = status_val
        survey.reviewed_at = datetime.utcnow()
        survey.reviewed_by = current_user.username
        db.commit()
        db.refresh(survey)
        has_audio = bool(survey.audio_url or (survey.audio_base64 and len(survey.audio_base64 or "") > 50))
        expose = auth.is_platform_responses_admin(current_user.username)
        return _to_survey_list_item(survey, has_audio, expose_audio=expose)
    finally:
        db.close()


@app.patch("/api/responses/review-bulk")
def patch_responses_review_bulk(
    payload: ResponseReviewBulkIn,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    _assert_can_mutate_responses(current_user.username)
    if not auth.is_platform_responses_admin(current_user.username):
        raise HTTPException(status_code=403, detail="Bulk review is limited to the platform admin account.")
    status_val = payload.review_status.strip().lower()
    if status_val not in {"pending", "approved", "rejected"}:
        raise HTTPException(status_code=400, detail="Invalid review_status")
    db: Session = SessionLocal()
    try:
        allowed = _survey_ids_in_scope(db, current_user.username, payload.ids)
        count = 0
        for survey in allowed:
            survey.review_status = status_val
            survey.reviewed_at = datetime.utcnow()
            survey.reviewed_by = current_user.username
            count += 1
        db.commit()
        return {"updated": count}
    finally:
        db.close()


@app.patch("/api/survey-users/{user_id}")
def patch_survey_user(
    user_id: int,
    payload: SurveyUserPatch,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    db = auth.AuthSessionLocal()
    try:
        row = db.query(auth.SurveyUser).filter(auth.SurveyUser.id == user_id).first()
        if not row or getattr(row, "is_responses_admin", False):
            raise HTTPException(status_code=404, detail="User not found")
        if not auth.is_listable_surveyor_user(row.username, row.display_name, row.mobile):
            raise HTTPException(status_code=404, detail="User not found")
        if payload.disabled is None:
            raise HTTPException(status_code=400, detail="No changes provided")
        row.disabled = bool(payload.disabled)
        db.commit()
        return {"ok": True, "disabled": row.disabled}
    finally:
        db.close()


@app.delete("/api/survey-users/{user_id}")
def delete_survey_user(
    user_id: int,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    db = auth.AuthSessionLocal()
    try:
        row = db.query(auth.SurveyUser).filter(auth.SurveyUser.id == user_id).first()
        if not row or getattr(row, "is_responses_admin", False):
            raise HTTPException(status_code=404, detail="User not found")
        if not auth.is_listable_surveyor_user(row.username, row.display_name, row.mobile):
            raise HTTPException(status_code=404, detail="User not found")
        db.delete(row)
        db.commit()
        return {"ok": True, "deleted": True}
    finally:
        db.close()


@app.get("/api/assemblies/{assembly_no}/deactivate-preview", response_model=DeactivatePreviewOut)
def preview_deactivate_assembly(
    assembly_no: int,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    db: Session = SessionLocal()
    try:
        row = db.query(Assembly).filter(Assembly.assembly_no == assembly_no).first()
        if not row:
            raise HTTPException(status_code=404, detail="Assembly not found")
        label = row.assembly_name_en or f"Assembly {assembly_no}"
        count = _count_responses_for_assembly(db, assembly_no)
        return DeactivatePreviewOut(response_count=count, label=label)
    finally:
        db.close()


@app.patch("/api/assemblies/{assembly_no}/deactivate")
def deactivate_assembly(
    assembly_no: int,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    db: Session = SessionLocal()
    try:
        row = db.query(Assembly).filter(Assembly.assembly_no == assembly_no).first()
        if not row:
            raise HTTPException(status_code=404, detail="Assembly not found")
        if not _db_has_column("assembly", "is_active"):
            raise HTTPException(
                status_code=501,
                detail="Soft-delete is not available until is_active is migrated on assembly.",
            )
        orphaned = _orphan_responses_for_assembly(db, assembly_no)
        _set_catalog_row_active(db, "assembly", "assembly_no", assembly_no, active=False)
        if _db_has_column("wards", "is_active"):
            db.execute(
                text("UPDATE wards SET is_active = :active_val WHERE assembly_no = :assembly_no"),
                {
                    "active_val": _catalog_is_active_db_value("wards", False),
                    "assembly_no": assembly_no,
                },
            )
        db.commit()
        return {"ok": True, "assembly_no": assembly_no, "responses_orphaned": orphaned}
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Could not deactivate assembly: {exc}") from exc
    finally:
        db.close()


@app.patch("/api/assemblies/{assembly_no}/activate")
def activate_assembly(
    assembly_no: int,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    _assert_can_mutate_responses(current_user.username)
    _assert_assembly_in_admin_scope(current_user.username, assembly_no)
    db: Session = SessionLocal()
    try:
        row = db.query(Assembly).filter(Assembly.assembly_no == assembly_no).first()
        if not row:
            raise HTTPException(status_code=404, detail="Assembly not found")
        if not _db_has_column("assembly", "is_active"):
            raise HTTPException(
                status_code=501,
                detail="Re-activate is not available until is_active is migrated on assembly.",
            )
        _set_catalog_row_active(db, "assembly", "assembly_no", assembly_no, active=True)
        if _db_has_column("wards", "is_active"):
            db.execute(
                text("UPDATE wards SET is_active = :active_val WHERE assembly_no = :assembly_no"),
                {
                    "active_val": _catalog_is_active_db_value("wards", True),
                    "assembly_no": assembly_no,
                },
            )
        if _db_has_column("booths", "is_active"):
            db.execute(
                text(
                    """
                    UPDATE booths SET is_active = :active_val
                    WHERE ward_id IN (SELECT id FROM wards WHERE assembly_no = :assembly_no)
                    """
                ),
                {
                    "active_val": _catalog_is_active_db_value("booths", True),
                    "assembly_no": assembly_no,
                },
            )
        db.commit()
        return {"ok": True, "assembly_no": assembly_no}
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Could not re-activate assembly: {exc}") from exc
    finally:
        db.close()


@app.delete("/api/assemblies/{assembly_no}")
def delete_assembly(
    assembly_no: int,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    """Permanently remove an assembly, its wards, booths, and ward questions."""
    scopes = auth.get_admin_assembly_scope_nos(current_user.username)
    if scopes is not None and assembly_no not in scopes:
        raise HTTPException(status_code=404, detail="Assembly not found")
    db: Session = SessionLocal()
    try:
        row = db.query(Assembly).filter(Assembly.assembly_no == assembly_no).first()
        if not row:
            raise HTTPException(status_code=404, detail="Assembly not found")
        orphaned = _orphan_responses_for_assembly(db, assembly_no)
        wards = db.query(Ward).filter(Ward.assembly_no == assembly_no).all()
        ward_ids = [w.id for w in wards]
        if ward_ids:
            db.query(Question).filter(Question.ward_id.in_(ward_ids)).delete(synchronize_session=False)
            db.query(Booth).filter(Booth.ward_id.in_(ward_ids)).delete(synchronize_session=False)
            db.query(SurveyFormConfigScope).filter(SurveyFormConfigScope.ward_id.in_(ward_ids)).delete(
                synchronize_session=False
            )
            db.query(Ward).filter(Ward.id.in_(ward_ids)).delete(synchronize_session=False)
        db.query(SurveyFormConfigScope).filter(SurveyFormConfigScope.assembly_no == assembly_no).delete(
            synchronize_session=False
        )
        db.execute(
            text("DELETE FROM survey.survey_admin_assembly_scopes WHERE assembly_no = :assembly_no"),
            {"assembly_no": assembly_no},
        )
        db.delete(row)
        db.commit()
        return {
            "ok": True,
            "assembly_no": assembly_no,
            "wards_deleted": len(ward_ids),
            "responses_orphaned": orphaned,
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Could not delete assembly: {exc}") from exc
    finally:
        db.close()


def _surveys_with_audio_for_assembly(db: Session, assembly_no: int) -> list[SurveyResponse]:
    row = db.query(Assembly).filter(Assembly.assembly_no == assembly_no).first()
    if not row:
        return []
    asm_name = (row.assembly_name_en or "").strip()
    ward_names = [
        (w.ward_name_en or "").strip()
        for w in db.query(Ward).filter(Ward.assembly_no == assembly_no).all()
        if (w.ward_name_en or "").strip()
    ]
    filters = []
    if asm_name:
        filters.append(func.trim(SurveyResponse.assembly) == asm_name)
    if ward_names:
        filters.append(SurveyResponse.gba_ward.in_(ward_names))
    if not filters:
        return []
    has_audio = or_(
        and_(SurveyResponse.audio_url.isnot(None), func.length(func.trim(SurveyResponse.audio_url)) > 0),
        func.coalesce(func.length(SurveyResponse.audio_base64), 0) > 50,
    )
    return db.query(SurveyResponse).filter(or_(*filters), has_audio).all()


def _assert_assembly_in_admin_scope(username: str, assembly_no: int) -> None:
    scopes = auth.get_admin_assembly_scope_nos(username)
    if scopes is not None and assembly_no not in scopes:
        raise HTTPException(status_code=404, detail="Assembly not found")


@app.get("/api/assemblies/{assembly_no}/audio-delete-preview")
def preview_delete_assembly_audio(
    assembly_no: int,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    _assert_can_mutate_responses(current_user.username)
    _assert_assembly_in_admin_scope(current_user.username, assembly_no)
    db: Session = SessionLocal()
    try:
        row = db.query(Assembly).filter(Assembly.assembly_no == assembly_no).first()
        if not row:
            raise HTTPException(status_code=404, detail="Assembly not found")
        surveys = _surveys_with_audio_for_assembly(db, assembly_no)
        return {
            "assembly_no": assembly_no,
            "label": row.assembly_name_en or f"Assembly {assembly_no}",
            "audio_count": len(surveys),
        }
    finally:
        db.close()


@app.delete("/api/assemblies/{assembly_no}/audio")
def delete_assembly_audio(
    assembly_no: int,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    """Remove stored survey audio for one assembly. Response answers are kept."""
    _assert_can_mutate_responses(current_user.username)
    _assert_assembly_in_admin_scope(current_user.username, assembly_no)
    db: Session = SessionLocal()
    try:
        row = db.query(Assembly).filter(Assembly.assembly_no == assembly_no).first()
        if not row:
            raise HTTPException(status_code=404, detail="Assembly not found")
        surveys = _surveys_with_audio_for_assembly(db, assembly_no)
        deleted = 0
        s3_failed = 0
        for survey in surveys:
            key = (survey.audio_url or "").strip()
            if key:
                try:
                    s3_storage.delete_audio_object(key)
                except Exception:
                    s3_failed += 1
            survey.audio_url = None
            survey.audio_base64 = None
            deleted += 1
        db.commit()
        return {
            "ok": True,
            "assembly_no": assembly_no,
            "audio_deleted": deleted,
            "s3_failed": s3_failed,
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Could not delete assembly audio: {exc}") from exc
    finally:
        db.close()


@app.get("/api/wards/{ward_id}/deactivate-preview", response_model=DeactivatePreviewOut)
def preview_deactivate_ward(
    ward_id: int,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    db: Session = SessionLocal()
    try:
        row = db.query(Ward).filter(Ward.id == ward_id).first()
        if not row:
            raise HTTPException(status_code=404, detail="Ward not found")
        label = row.ward_name_en or f"Ward #{ward_id}"
        count = _count_responses_for_ward_name(db, label)
        return DeactivatePreviewOut(response_count=count, label=label)
    finally:
        db.close()


@app.patch("/api/wards/{ward_id}/deactivate")
def deactivate_ward(
    ward_id: int,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    db: Session = SessionLocal()
    try:
        row = db.query(Ward).filter(Ward.id == ward_id).first()
        if not row:
            raise HTTPException(status_code=404, detail="Ward not found")
        if not _db_has_column("wards", "is_active"):
            raise HTTPException(
                status_code=501,
                detail="Soft-delete is not available until is_active is migrated on wards.",
            )
        ward_name = row.ward_name_en or ""
        orphaned = _orphan_responses_for_ward_name(db, ward_name)
        _set_catalog_row_active(db, "wards", "id", ward_id, active=False)
        if _db_has_column("booths", "is_active"):
            db.execute(
                text("UPDATE booths SET is_active = :active_val WHERE ward_id = :ward_id"),
                {
                    "active_val": _catalog_is_active_db_value("booths", False),
                    "ward_id": ward_id,
                },
            )
        db.commit()
        return {"ok": True, "ward_id": ward_id, "responses_orphaned": orphaned}
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Could not deactivate ward: {exc}") from exc
    finally:
        db.close()


def _assembly_is_active(db: Session, assembly_no: int | None) -> bool:
    if assembly_no is None or not _db_has_column("assembly", "is_active"):
        return True
    row = db.execute(
        text("SELECT is_active FROM assembly WHERE assembly_no = :assembly_no"),
        {"assembly_no": assembly_no},
    ).first()
    if row is None:
        return True
    return _catalog_row_is_active(row[0])


def _ward_form_link_enabled(db: Session, ward_id: int) -> bool:
    if not _db_has_column("wards", "form_link_enabled"):
        return True
    row = db.execute(
        text("SELECT form_link_enabled FROM wards WHERE id = :id"),
        {"id": ward_id},
    ).first()
    if row is None:
        return True
    return _catalog_row_is_active(row[0])


@app.patch("/api/wards/{ward_id}/activate")
def activate_ward(
    ward_id: int,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    _assert_can_mutate_responses(current_user.username)
    db: Session = SessionLocal()
    try:
        row = db.query(Ward).filter(Ward.id == ward_id).first()
        if not row:
            raise HTTPException(status_code=404, detail="Ward not found")
        if row.assembly_no is not None:
            _assert_assembly_in_admin_scope(current_user.username, row.assembly_no)
        if not _db_has_column("wards", "is_active"):
            raise HTTPException(
                status_code=501,
                detail="Re-activate is not available until is_active is migrated on wards.",
            )
        if row.assembly_no is not None and not _assembly_is_active(db, row.assembly_no):
            _set_catalog_row_active(db, "assembly", "assembly_no", row.assembly_no, active=True)
        _set_catalog_row_active(db, "wards", "id", ward_id, active=True)
        if _db_has_column("booths", "is_active"):
            db.execute(
                text("UPDATE booths SET is_active = :active_val WHERE ward_id = :ward_id"),
                {
                    "active_val": _catalog_is_active_db_value("booths", True),
                    "ward_id": ward_id,
                },
            )
        db.commit()
        return {"ok": True, "ward_id": ward_id}
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Could not re-activate ward: {exc}") from exc
    finally:
        db.close()


@app.patch("/api/wards/{ward_id}/form-link")
def set_ward_form_link(
    ward_id: int,
    payload: FormLinkUpdate,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    _assert_can_mutate_responses(current_user.username)
    db: Session = SessionLocal()
    try:
        row = db.query(Ward).filter(Ward.id == ward_id).first()
        if not row:
            raise HTTPException(status_code=404, detail="Ward not found")
        if row.assembly_no is not None:
            _assert_assembly_in_admin_scope(current_user.username, row.assembly_no)
        if not _db_has_column("wards", "form_link_enabled"):
            raise HTTPException(
                status_code=501,
                detail="Form link enable/disable is not available until form_link_enabled is migrated on wards.",
            )
        link_type = _db_column_data_type("wards", "form_link_enabled")
        enabled_val = (
            (1 if payload.enabled else 0)
            if link_type in {"integer", "smallint", "bigint"}
            else payload.enabled
        )
        db.execute(
            text("UPDATE wards SET form_link_enabled = :enabled WHERE id = :id"),
            {"enabled": enabled_val, "id": ward_id},
        )
        db.commit()
        return {"ok": True, "ward_id": ward_id, "form_link_enabled": payload.enabled}
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Could not update form link: {exc}") from exc
    finally:
        db.close()


@app.get("/docs/fixtures/booth_import_sample.xlsx")
def booth_import_sample():
    path = Path(__file__).resolve().parent / "docs" / "fixtures" / "booth_import_sample.xlsx"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Template file not found")
    return FileResponse(
        path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="booth_import_sample.xlsx",
    )


@app.post("/api/wards/{ward_id}/booths/import", response_model=BoothImportOut)
async def import_ward_booths(
    ward_id: int,
    file: UploadFile = File(...),
    mode: str = Query("replace"),
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    from booth_import import parse_booth_rows

    raw = await file.read()
    parsed, errors = parse_booth_rows(raw)
    if not parsed:
        detail = "; ".join(errors) if errors else "No booth rows found in spreadsheet"
        if "openpyxl" in detail.lower():
            detail = (
                f"{detail} Run: pip install -r requirements.txt on the API server, then restart the API."
            )
        raise HTTPException(status_code=400, detail=detail)
    db: Session = SessionLocal()
    try:
        ward = (
            db.query(Ward)
            .options(_ward_read_options())
            .filter(Ward.id == ward_id)
            .first()
        )
        if not ward:
            raise HTTPException(status_code=404, detail="Ward not found")
        booths_active_supported = _db_has_column("booths", "is_active")
        inserted = updated = deactivated = 0
        seen: set[str] = set()
        for item in parsed:
            booth_no = item["booth_no"]
            seen.add(booth_no)
            existing = (
                db.query(Booth)
                .options(_booth_read_options())
                .filter(Booth.ward_id == ward_id, Booth.booth_no == booth_no)
                .first()
            )
            if existing:
                existing.booth_add_en = item["booth_add_en"]
                if booths_active_supported:
                    _set_catalog_row_active(db, "booths", "id", existing.id, active=True)
                updated += 1
            else:
                booth = Booth(
                    ward_id=ward_id,
                    booth_no=booth_no,
                    booth_add_en=item["booth_add_en"],
                )
                db.add(booth)
                db.flush()
                if booths_active_supported:
                    _set_catalog_row_active(db, "booths", "id", booth.id, active=True)
                inserted += 1
        if mode == "replace" and booths_active_supported:
            stale = (
                db.query(Booth)
                .options(_booth_read_options())
                .filter(Booth.ward_id == ward_id)
                .all()
            )
            for booth in stale:
                if booth.booth_no in seen:
                    continue
                active_row = db.execute(
                    text("SELECT is_active FROM booths WHERE id = :id"),
                    {"id": booth.id},
                ).first()
                if active_row is not None and not _catalog_row_is_active(active_row[0]):
                    continue
                _set_catalog_row_active(db, "booths", "id", booth.id, active=False)
                deactivated += 1
        db.commit()
        return BoothImportOut(inserted=inserted, updated=updated, deactivated=deactivated, errors=errors)
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Booth import failed: {exc}",
        ) from exc
    finally:
        db.close()


def _survey_has_audio_expr():
    audio_url_present = and_(
        SurveyResponse.audio_url.isnot(None),
        func.length(func.trim(SurveyResponse.audio_url)) > 0,
    )
    return or_(
        audio_url_present,
        func.coalesce(func.length(SurveyResponse.audio_base64), 0) > 50,
    )


def _resolve_audio_link(survey: SurveyResponse) -> str | None:
    if not survey.audio_url:
        return None
    try:
        return s3_storage.get_playback_url(survey.audio_url)
    except Exception:
        return None


def _to_survey_list_item(
    survey: SurveyResponse,
    has_audio: bool,
    *,
    expose_audio: bool = True,
) -> SurveyListRead:
    return SurveyListRead(
        id=survey.id,
        assembly=survey.assembly,
        gba_ward=survey.gba_ward,
        polling_station_name=survey.polling_station_name,
        polling_station_number=survey.polling_station_number,
        surveyor_name=survey.surveyor_name,
        surveyor_mobile=survey.surveyor_mobile,
        interviewer_name=survey.interviewer_name,
        interviewer_age=survey.interviewer_age,
        interviewer_gender=survey.interviewer_gender,
        interviewer_caste=survey.interviewer_caste,
        interviewer_community=survey.interviewer_community,
        interviewer_mobile=survey.interviewer_mobile,
        interviewer_education=survey.interviewer_education,
        interviewer_work=survey.interviewer_work,
        q1=survey.q1,
        q2=survey.q2,
        q3=survey.q3,
        q4=survey.q4,
        candidate_priority1=survey.candidate_priority1,
        candidate_priority2=survey.candidate_priority2,
        candidate_priority3=survey.candidate_priority3,
        candidate_priority4=survey.candidate_priority4,
        candidate_priority5=survey.candidate_priority5,
        latitude=survey.latitude,
        longitude=survey.longitude,
        audio_url=survey.audio_url if expose_audio else None,
        has_audio=bool(has_audio),
        audio_link=_resolve_audio_link(survey) if expose_audio and has_audio else None,
        dynamic_answers=survey.dynamic_answers,
        review_status=getattr(survey, "review_status", None) or "pending",
        created_at=survey.created_at,
    )


FIELD_RECORDS_UNASSIGNED_ASSEMBLY = "__unassigned_assembly__"
FIELD_RECORDS_UNASSIGNED_WARD = "__unassigned_ward__"
_SURVEY_STARTED_META = "_surveyStartedAt"
_SURVEY_ENDED_META = "_surveyEndedAt"


def _parse_survey_meta_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.utcfromtimestamp(ts)
        except (OSError, OverflowError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _survey_duration_seconds(survey: SurveyResponse) -> float | None:
    raw = survey.dynamic_answers
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    start = _parse_survey_meta_datetime(parsed.get(_SURVEY_STARTED_META))
    end = _parse_survey_meta_datetime(parsed.get(_SURVEY_ENDED_META))
    if not start or not end:
        return None
    delta = (end - start).total_seconds()
    if not isinstance(delta, (int, float)) or delta < 0:
        return None
    return float(delta)


def _filter_surveys_field_records(
    surveys: list,
    ward_mode: str,
    ward_selected: str,
    review_status: str,
    dur_min: float | None,
    dur_max: float | None,
    column_filters: dict[str, list[str]] | None = None,
) -> list:
    from field_record_columns import survey_matches_column_filters
    mode = (ward_mode or "all").strip().lower()
    selected = [part.strip() for part in (ward_selected or "").split(",") if part.strip()]
    review = (review_status or "all").strip().lower()

    rows = surveys
    if mode == "none":
        rows = []
    elif mode == "partial" and selected:
        selected_set = set(selected)

        def ward_match(survey: SurveyResponse) -> bool:
            if (
                FIELD_RECORDS_UNASSIGNED_ASSEMBLY in selected_set
                and not (survey.assembly or "").strip()
            ):
                return True
            if FIELD_RECORDS_UNASSIGNED_WARD in selected_set and not (survey.gba_ward or "").strip():
                return True
            ward = (survey.gba_ward or "").strip()
            return bool(ward) and ward in selected_set

        rows = [survey for survey in rows if ward_match(survey)]

    if review in {"pending", "approved", "rejected"}:
        rows = [
            survey
            for survey in rows
            if (getattr(survey, "review_status", None) or "pending").strip().lower() == review
        ]

    if dur_min is not None or dur_max is not None:
        filtered: list = []
        for survey in rows:
            sec = _survey_duration_seconds(survey)
            if sec is None:
                continue
            if dur_min is not None and sec < dur_min:
                continue
            if dur_max is not None and sec > dur_max:
                continue
            filtered.append(survey)
        rows = filtered

    if column_filters:
        rows = [survey for survey in rows if survey_matches_column_filters(survey, column_filters)]

    return rows


def _survey_is_deleted(survey: SurveyResponse) -> bool:
    return getattr(survey, "deleted_at", None) is not None


def _apply_record_set(surveys: list, record_set: str) -> list:
    mode = (record_set or "active").strip().lower()
    if mode == "deleted":
        return [survey for survey in surveys if _survey_is_deleted(survey)]
    active = [survey for survey in surveys if not _survey_is_deleted(survey)]
    if mode == "insights":
        return [
            survey
            for survey in active
            if (getattr(survey, "review_status", None) or "pending").strip().lower() == "approved"
        ]
    return active


def _field_records_scope_surveys(db: Session, username: str, *, slim: bool = False) -> list:
    row_pairs = _scoped_survey_row_pairs(db, username, slim=slim)
    return [survey for survey, _has in row_pairs]


def _ward_to_assembly_name_map(db: Session) -> dict[str, str]:
    assemblies = _sql_list_assemblies(db, include_inactive=True)
    by_no = {
        row.assembly_no: (row.assembly_name_en or "").strip() or f"Assembly {row.assembly_no}"
        for row in assemblies
    }
    wards = _sql_list_wards(db, include_inactive=True)
    mapping: dict[str, str] = {}
    for ward in wards:
        name = (ward.ward_name_en or "").strip()
        if not name or ward.assembly_no is None:
            continue
        assembly = by_no.get(ward.assembly_no)
        if assembly:
            mapping[name] = assembly
    return mapping


def _survey_dashboard_load_options():
    return (
        load_only(
            SurveyResponse.id,
            SurveyResponse.assembly,
            SurveyResponse.gba_ward,
            SurveyResponse.polling_station_name,
            SurveyResponse.polling_station_number,
            SurveyResponse.surveyor_name,
            SurveyResponse.surveyor_mobile,
            SurveyResponse.interviewer_name,
            SurveyResponse.interviewer_age,
            SurveyResponse.interviewer_gender,
            SurveyResponse.interviewer_caste,
            SurveyResponse.interviewer_community,
            SurveyResponse.interviewer_mobile,
            SurveyResponse.interviewer_education,
            SurveyResponse.interviewer_work,
            SurveyResponse.q1,
            SurveyResponse.q2,
            SurveyResponse.q3,
            SurveyResponse.q4,
            SurveyResponse.candidate_priority1,
            SurveyResponse.candidate_priority2,
            SurveyResponse.candidate_priority3,
            SurveyResponse.candidate_priority4,
            SurveyResponse.candidate_priority5,
            SurveyResponse.latitude,
            SurveyResponse.longitude,
            SurveyResponse.audio_url,
            SurveyResponse.dynamic_answers,
            SurveyResponse.review_status,
            SurveyResponse.deleted_at,
            SurveyResponse.created_at,
        ),
        defer(SurveyResponse.audio_base64),
    )


def _scoped_survey_row_pairs(
    db: Session, username: str, *, slim: bool = False
) -> list[tuple[SurveyResponse, bool]]:
    if slim:
        rows = (
            db.query(SurveyResponse, _survey_has_audio_expr().label("has_audio"))
            .options(*_survey_dashboard_load_options())
            .order_by(SurveyResponse.created_at.desc())
            .all()
        )
        row_pairs = list(rows)
    else:
        rows = (
            db.query(SurveyResponse, _survey_has_audio_expr().label("has_audio"))
            .options(defer(SurveyResponse.audio_base64))
            .order_by(SurveyResponse.created_at.desc())
            .all()
        )
        row_pairs = list(rows)
    scopes = auth.get_admin_assembly_scope_nos(username)
    if scopes is not None:
        scoped = _filter_surveys_for_admin(
            db, [survey for survey, _has in row_pairs], username
        )
        allowed_ids = {survey.id for survey in scoped}
        row_pairs = [(s, ha) for s, ha in row_pairs if s.id in allowed_ids]
    return row_pairs


@app.get("/api/responses", response_model=PaginatedSurveyListOut)
def read_surveys(
    current_user: auth.User = Depends(auth.require_responses_admin),
    limit: int = Query(50, ge=0, le=500),
    offset: int = Query(0, ge=0),
    all_records: bool = Query(False, alias="all"),
    slim: bool = Query(False),
    ward_mode: str = Query("all"),
    ward_selected: str = Query(""),
    review_status: str = Query("all"),
    dur_min: float | None = Query(None, ge=0),
    dur_max: float | None = Query(None, ge=0),
    column_filters: str = Query(""),
    record_set: str = Query("active"),
):
    from field_record_columns import parse_column_filters_json

    db: Session = SessionLocal()
    try:
        use_slim = slim
        parsed_column_filters = parse_column_filters_json(column_filters)
        row_pairs = _scoped_survey_row_pairs(db, current_user.username, slim=use_slim)
        scoped_surveys = _apply_record_set([survey for survey, _has in row_pairs], record_set)
        scoped_total = len(scoped_surveys)
        unassigned_assembly_count = sum(1 for s in scoped_surveys if not (s.assembly or "").strip())
        unassigned_ward_count = sum(1 for s in scoped_surveys if not (s.gba_ward or "").strip())

        filtered_surveys = _filter_surveys_field_records(
            scoped_surveys,
            ward_mode,
            ward_selected,
            review_status,
            dur_min,
            dur_max,
            parsed_column_filters,
        )
        filtered_ids = {s.id for s in filtered_surveys}
        scoped_ids = {s.id for s in scoped_surveys}
        filtered_pairs = [(s, ha) for s, ha in row_pairs if s.id in filtered_ids and s.id in scoped_ids]
        total = len(filtered_pairs)

        effective_limit = total if all_records or limit == 0 else limit
        page_pairs = filtered_pairs[offset : offset + effective_limit] if effective_limit else []

        expose_audio = auth.is_platform_responses_admin(current_user.username) and not use_slim
        items = [
            _to_survey_list_item(survey, bool(has_audio), expose_audio=expose_audio)
            for survey, has_audio in page_pairs
        ]
        return PaginatedSurveyListOut(
            items=items,
            total=total,
            limit=effective_limit,
            offset=offset,
            scoped_total=scoped_total,
            unassigned_assembly_count=unassigned_assembly_count,
            unassigned_ward_count=unassigned_ward_count,
        )
    finally:
        db.close()


@app.get("/api/field-records/column-values", response_model=ColumnValuesOut)
def field_records_column_values(
    current_user: auth.User = Depends(auth.require_responses_admin),
    column: str = Query(..., min_length=1),
    search: str = Query(""),
    limit: int = Query(30, ge=1, le=200),
    offset: int = Query(0, ge=0),
    ward_mode: str = Query("all"),
    ward_selected: str = Query(""),
    review_status: str = Query("all"),
    dur_min: float | None = Query(None, ge=0),
    dur_max: float | None = Query(None, ge=0),
    column_filters: str = Query(""),
    record_set: str = Query("active"),
):
    from field_record_columns import distinct_column_values, parse_column_filters_json

    db: Session = SessionLocal()
    try:
        parsed_filters = parse_column_filters_json(column_filters)
        parsed_filters.pop(column, None)
        scoped = _apply_record_set(
            _field_records_scope_surveys(db, current_user.username, slim=True),
            record_set,
        )
        filtered = _filter_surveys_field_records(
            scoped,
            ward_mode,
            ward_selected,
            review_status,
            dur_min,
            dur_max,
            parsed_filters,
        )
        items, total = distinct_column_values(
            filtered,
            column,
            search=search,
            limit=limit,
            offset=offset,
        )
        return ColumnValuesOut(items=items, total=total, limit=limit, offset=offset)
    finally:
        db.close()


@app.get("/api/volunteer-analysis", response_model=PaginatedVolunteerAnalysisOut)
def volunteer_analysis_rows(
    current_user: auth.User = Depends(auth.require_responses_admin),
    view: str = Query("surveyor"),
    sort: str = Query("responses"),
    limit: int = Query(25, ge=1, le=500),
    offset: int = Query(0, ge=0),
    assembly_mode: str = Query("all"),
    assembly_selected: str = Query(""),
    ward_mode: str = Query("all"),
    ward_selected: str = Query(""),
    column_filters: str = Query(""),
):
    from field_record_columns import parse_column_filters_json
    import volunteer_analysis as va

    db: Session = SessionLocal()
    try:
        ward_map = _ward_to_assembly_name_map(db)
        scoped = _apply_record_set(
            _field_records_scope_surveys(db, current_user.username, slim=True),
            "active",
        )
        assembly_selected_list = [p.strip() for p in (assembly_selected or "").split(",") if p.strip()]
        ward_selected_list = [p.strip() for p in (ward_selected or "").split(",") if p.strip()]

        def assembly_for(survey):
            return va.effective_assembly_for_survey(survey, ward_map)

        rows_in_scope = va.filter_by_assembly_selection(
            scoped, assembly_mode, assembly_selected_list, assembly_for
        )
        rows_in_scope = va.filter_by_ward_selection(
            rows_in_scope,
            ward_mode,
            ward_selected_list,
            lambda s: (getattr(s, "gba_ward", None) or ""),
        )
        aggregated = va.aggregate_rows(rows_in_scope, view, assembly_for)
        parsed_filters = parse_column_filters_json(column_filters)
        if parsed_filters:
            aggregated = [row for row in aggregated if va.analysis_matches_column_filters(row, parsed_filters)]
        aggregated = va.sort_analysis_rows(aggregated, sort)
        total = len(aggregated)
        page = aggregated[offset : offset + limit]
        return PaginatedVolunteerAnalysisOut(
            items=[VolunteerAnalysisRowOut(**row) for row in page],
            total=total,
            limit=limit,
            offset=offset,
        )
    finally:
        db.close()


@app.get("/api/volunteer-analysis/column-values", response_model=ColumnValuesOut)
def volunteer_analysis_column_values(
    current_user: auth.User = Depends(auth.require_responses_admin),
    column: str = Query(..., min_length=1),
    view: str = Query("surveyor"),
    sort: str = Query("responses"),
    search: str = Query(""),
    limit: int = Query(30, ge=1, le=200),
    offset: int = Query(0, ge=0),
    assembly_mode: str = Query("all"),
    assembly_selected: str = Query(""),
    ward_mode: str = Query("all"),
    ward_selected: str = Query(""),
    column_filters: str = Query(""),
):
    from field_record_columns import parse_column_filters_json
    import volunteer_analysis as va

    db: Session = SessionLocal()
    try:
        ward_map = _ward_to_assembly_name_map(db)
        scoped = _apply_record_set(
            _field_records_scope_surveys(db, current_user.username, slim=True),
            "active",
        )
        assembly_selected_list = [p.strip() for p in (assembly_selected or "").split(",") if p.strip()]
        ward_selected_list = [p.strip() for p in (ward_selected or "").split(",") if p.strip()]

        def assembly_for(survey):
            return va.effective_assembly_for_survey(survey, ward_map)

        rows_in_scope = va.filter_by_assembly_selection(
            scoped, assembly_mode, assembly_selected_list, assembly_for
        )
        rows_in_scope = va.filter_by_ward_selection(
            rows_in_scope,
            ward_mode,
            ward_selected_list,
            lambda s: (getattr(s, "gba_ward", None) or ""),
        )
        aggregated = va.aggregate_rows(rows_in_scope, view, assembly_for)
        parsed_filters = parse_column_filters_json(column_filters)
        parsed_filters.pop(column, None)
        if parsed_filters:
            aggregated = [row for row in aggregated if va.analysis_matches_column_filters(row, parsed_filters)]
        aggregated = va.sort_analysis_rows(aggregated, sort)
        items, total = va.analysis_distinct_column_values(
            aggregated,
            column,
            search=search,
            limit=limit,
            offset=offset,
        )
        return ColumnValuesOut(items=items, total=total, limit=limit, offset=offset)
    finally:
        db.close()


@app.get("/api/responses/{survey_id}/audio", response_model=AudioPlaybackOut)
def get_response_audio(
    survey_id: int,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    db: Session = SessionLocal()
    try:
        if not auth.is_platform_responses_admin(current_user.username):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Survey audio is limited to the platform admin account.",
            )
        survey = db.query(SurveyResponse).filter(SurveyResponse.id == survey_id).first()
        if not survey:
            raise HTTPException(status_code=404, detail="Survey not found")
        scope = _admin_assembly_scope_no(current_user.username)
        if scope is not None and not _survey_in_admin_assembly_scope(db, survey, scope):
            raise HTTPException(status_code=404, detail="Survey not found")

        if survey.audio_url:
            try:
                return AudioPlaybackOut(
                    url=s3_storage.get_playback_url(survey.audio_url),
                    source="s3",
                )
            except Exception as exc:
                raise HTTPException(status_code=500, detail=f"Could not generate audio URL: {exc}") from exc

        if survey.audio_base64 and len(survey.audio_base64.strip()) > 50:
            return AudioPlaybackOut(
                url=s3_storage.to_data_url(survey.audio_base64),
                source="legacy",
            )

        raise HTTPException(status_code=404, detail="No audio for this survey")
    finally:
        db.close()


@app.get("/api/responses/{survey_id}/audio/download")
def download_response_audio(
    survey_id: int,
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    db: Session = SessionLocal()
    try:
        if not auth.is_platform_responses_admin(current_user.username):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Survey audio is limited to the platform admin account.",
            )
        survey = db.query(SurveyResponse).filter(SurveyResponse.id == survey_id).first()
        if not survey:
            raise HTTPException(status_code=404, detail="Survey not found")
        scope = _admin_assembly_scope_no(current_user.username)
        if scope is not None and not _survey_in_admin_assembly_scope(db, survey, scope):
            raise HTTPException(status_code=404, detail="Survey not found")

        if survey.audio_url:
            try:
                audio_bytes, content_type = s3_storage.fetch_audio_object(survey.audio_url)
            except Exception as exc:
                raise HTTPException(status_code=500, detail=f"Could not download audio: {exc}") from exc
            ext = survey.audio_url.rsplit(".", 1)[-1] if "." in survey.audio_url else "webm"
            filename = f"survey-{survey_id}.{ext}"
            return Response(
                content=audio_bytes,
                media_type=content_type,
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )

        if survey.audio_base64 and len(survey.audio_base64.strip()) > 50:
            try:
                audio_bytes, content_type = s3_storage.parse_audio_base64(survey.audio_base64)
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Invalid legacy audio: {exc}") from exc
            ext = s3_storage._extension_for_content_type(content_type)
            return Response(
                content=audio_bytes,
                media_type=content_type,
                headers={
                    "Content-Disposition": f'attachment; filename="survey-{survey_id}.{ext}"',
                },
            )

        raise HTTPException(status_code=404, detail="No audio for this survey")
    finally:
        db.close()


def _normalize_survey_ward_link(raw: str) -> str:
    from urllib.parse import unquote

    value = (raw or "").strip()
    for _ in range(3):
        try:
            decoded = unquote(value)
            if decoded == value:
                break
            value = decoded.strip()
        except Exception:
            break
    return " ".join(value.split()).lower()


def _find_ward_row_for_survey_link(db: Session, linked: str) -> dict | None:
    target = _normalize_survey_ward_link(linked)
    if not target:
        return None
    local_sel = ", ward_name_local" if _db_has_column("wards", "ward_name_local") else ""
    active_sel = ", is_active" if _db_has_column("wards", "is_active") else ""
    active_clause = _sql_active_clause("wards")
    row = (
        db.execute(
            text(
                f"""
                SELECT id, ward_name_en, assembly_no{local_sel}{active_sel}
                FROM wards
                WHERE ward_name_en IS NOT NULL{active_clause}
                  AND lower(regexp_replace(trim(ward_name_en), '\\s+', ' ', 'g')) = :target
                LIMIT 1
                """
            ),
            {"target": target},
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None


@app.get("/api/survey-bootstrap", response_model=SurveyBootstrapOut)
def get_survey_bootstrap(ward: str = Query(..., min_length=1)):
    """
    Resolve ?ward= survey link in one query batch: ward, assembly label, booths, form config, questions.
    Avoids downloading full /api/wards and /api/assemblies catalogs on mobile networks.
    """
    db: Session = SessionLocal()
    try:
        ward_row = _find_ward_row_for_survey_link(db, ward)
        if not ward_row:
            defaults = _resolve_form_config(db, assembly_no=None, ward_id=None)
            source = _form_config_resolved_from(db, assembly_no=None, ward_id=None)
            return SurveyBootstrapOut(
                ward=None,
                assembly=None,
                booths=[],
                form_config=FormConfigOut(**defaults, resolvedFrom=source),
                questions=[],
            )

        ward_id = int(ward_row["id"])
        if not _ward_form_link_enabled(db, ward_id):
            raise HTTPException(status_code=403, detail="This survey form link is disabled.")
        asm_no = ward_row.get("assembly_no")
        assembly_no = int(asm_no) if asm_no is not None else None
        if assembly_no is not None and not _assembly_is_active(db, assembly_no):
            raise HTTPException(status_code=403, detail="This survey form link is disabled.")
        local_sel = bool(_db_has_column("wards", "ward_name_local"))
        active_sel = bool(_db_has_column("wards", "is_active"))
        is_active = None
        if active_sel:
            raw = ward_row.get("is_active")
            is_active = raw in (None, True, 1, "1", "t", "true")
        ward_out = WardOut(
            id=ward_id,
            ward_name_en=ward_row.get("ward_name_en"),
            ward_name_local=ward_row.get("ward_name_local") if local_sel else None,
            assembly_no=assembly_no,
            is_active=is_active,
        )

        assembly_out: AssemblyOut | None = None
        if assembly_no:
            asm = db.query(Assembly).filter(Assembly.assembly_no == assembly_no).first()
            if asm:
                assembly_out = AssemblyOut.model_validate(asm)
            else:
                assembly_out = AssemblyOut(
                    assembly_no=assembly_no,
                    assembly_name_en=f"Assembly {assembly_no}",
                )

        booths = _sql_list_booths(db, ward_id)
        cfg = _resolve_form_config(db, assembly_no=assembly_no, ward_id=ward_id)
        source = _form_config_resolved_from(db, assembly_no=assembly_no, ward_id=ward_id)
        questions = _ordered_ward_questions(db, ward_id)
        return SurveyBootstrapOut(
            ward=ward_out,
            assembly=assembly_out,
            booths=booths,
            form_config=FormConfigOut(**cfg, resolvedFrom=source),
            questions=[QuestionOut.model_validate(q) for q in questions],
        )
    finally:
        db.close()


@app.get("/api/survey-form-config", response_model=FormConfigOut)
def get_survey_form_config(
    assembly_no: int | None = Query(None),
    ward_id: int | None = Query(None),
):
    db: Session = SessionLocal()
    try:
        cfg = _resolve_form_config(db, assembly_no=assembly_no, ward_id=ward_id)
        source = _form_config_resolved_from(db, assembly_no=assembly_no, ward_id=ward_id)
        return FormConfigOut(**cfg, resolvedFrom=source)
    finally:
        db.close()


@app.put("/api/survey-form-config", response_model=FormConfigOut)
def update_survey_form_config(
    payload: FormConfigUpdate,
    assembly_no: int | None = Query(None),
    ward_id: int | None = Query(None),
    current_user: auth.User = Depends(auth.require_responses_admin),
):
    if not auth.can_configure_form_fields(current_user.username):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Field supervisors cannot change form field settings.",
        )
    db: Session = SessionLocal()
    try:
        raw = payload.model_dump(exclude_unset=True)
        scope_ward = raw.pop("scope_ward_id", None)
        scope_asm = raw.pop("scope_assembly_no", None)
        if scope_ward is None:
            scope_ward = ward_id
        if scope_asm is None:
            scope_asm = assembly_no
        _assert_admin_assembly_scope(current_user.username, scope_asm)
        _assert_admin_ward_scope(db, current_user.username, scope_ward)
        if _admin_assembly_scope_no(current_user.username) is not None and scope_asm is None and scope_ward is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Choose an assembly or ward in Configuration Scope. Global defaults are only for platform admins.",
            )
        normalized = form_config.config_from_update(raw)
        saved = _save_scoped_form_config(
            db,
            normalized,
            assembly_no=scope_asm,
            ward_id=scope_ward,
        )
        source = _form_config_resolved_from(db, assembly_no=scope_asm, ward_id=scope_ward)
        return FormConfigOut(**saved, resolvedFrom=source)
    finally:
        db.close()


@app.post("/api/surveys/upload-audio", response_model=AudioUploadOut)
async def upload_survey_audio_file(
    audio: UploadFile = File(...),
    current_user: auth.User | None = Depends(auth.get_optional_user),
):
    if current_user and auth.is_submit_blocked_username(current_user.username):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin accounts cannot submit survey responses.",
        )

    content = await audio.read()
    if len(content) < 50:
        raise HTTPException(status_code=400, detail="Audio file is too small")
    if len(content) > MAX_AUDIO_UPLOAD_BYTES:
        limit_mb = MAX_AUDIO_UPLOAD_BYTES / (1024 * 1024)
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Audio file is too large. Maximum allowed size is {limit_mb:.0f} MB.",
        )

    content_type = (audio.content_type or "audio/m4a").split(";")[0].strip().lower()
    if not content_type.startswith("audio/"):
        content_type = "audio/m4a"

    if not s3_storage.is_configured():
        raise HTTPException(
            status_code=503,
            detail="Audio upload requires S3 configuration on the server.",
        )

    try:
        audio_key = s3_storage.upload_survey_audio_bytes(content, content_type)
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to upload audio: {exc}",
        ) from exc

    return AudioUploadOut(audioKey=audio_key)


@app.post("/surveys", response_model=SurveyOut)
async def create_survey(
    payload: SurveyCreate,
    current_user: auth.User | None = Depends(auth.get_optional_user),
):
    if current_user and auth.is_submit_blocked_username(current_user.username):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin accounts cannot submit survey responses.",
        )

    audio_url: str | None = None
    audio_base64: str | None = payload.audio_base64

    if payload.audioKey and payload.audioKey.strip():
        audio_url = payload.audioKey.strip()
        audio_base64 = None
    elif payload.audio_base64 and payload.audio_base64.strip():
        if s3_storage.is_configured():
            try:
                audio_url = s3_storage.upload_survey_audio(payload.audio_base64)
                audio_base64 = None
            except Exception as exc:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=f"Failed to upload audio to S3: {exc}",
                ) from exc
        else:
            print("[survey] S3 not configured — storing audio as base64 fallback.")

    db: Session = SessionLocal()
    try:
        ward_name = (payload.gbaWard or "").strip()
        if ward_name:
            ward_row = (
                db.query(Ward)
                .options(_ward_read_options())
                .filter(Ward.ward_name_en == ward_name)
                .first()
            )
            if ward_row and _db_has_column("wards", "is_active"):
                active_row = db.execute(
                    text("SELECT is_active FROM wards WHERE id = :id"),
                    {"id": ward_row.id},
                ).first()
                if active_row is not None and active_row[0] in (0, False):
                    raise HTTPException(status_code=400, detail="This ward is inactive.")
            if ward_row and not _ward_form_link_enabled(db, ward_row.id):
                raise HTTPException(status_code=400, detail="This survey form link is disabled.")
        if payload.clientSubmissionId:
            existing = (
                db.query(SurveyResponse)
                .filter(SurveyResponse.client_submission_id == payload.clientSubmissionId.strip())
                .first()
            )
            if existing:
                return existing
        resolved_assembly = _resolve_assembly_label(
            db,
            payload.assembly,
            payload.gbaWard,
            payload.dynamicAnswers,
        )
        survey = SurveyResponse(
            assembly=resolved_assembly,
            gba_ward=payload.gbaWard,
            polling_station_name=payload.pollingStationName,
            polling_station_number=payload.pollingStationNumber,
            surveyor_name=payload.surveyorName,
            surveyor_mobile=payload.surveyorMobile,
            interviewer_name=payload.interviewerName,
            interviewer_age=payload.interviewerAge,
            interviewer_gender=payload.interviewerGender,
            interviewer_caste=payload.interviewerCaste,
            interviewer_community=payload.interviewerCommunity,
            interviewer_mobile=payload.interviewerMobile,
            interviewer_education=payload.interviewerEducation,
            interviewer_work=payload.interviewerWork,
            q1=payload.q1,
            q2=payload.q2,
            q3=payload.q3,
            q4=payload.q4,
            candidate_priority1=payload.candidatePriority1 or "",
            candidate_priority2=payload.candidatePriority2 or "",
            candidate_priority3=payload.candidatePriority3 or "",
            candidate_priority4=payload.candidatePriority4 or "",
            candidate_priority5=payload.candidatePriority5 or "",
            latitude=payload.latitude,
            longitude=payload.longitude,
            audio_base64=audio_base64,
            audio_url=audio_url,
            dynamic_answers=payload.dynamicAnswers,
            client_submission_id=(payload.clientSubmissionId or "").strip() or None,
            review_status="pending",
        )
        db.add(survey)
        db.commit()
        db.refresh(survey)
        return survey
    finally:
        db.close()


@app.get("/api/assemblies", response_model=List[AssemblyOut])
def get_assemblies(include_inactive: bool = Query(False)):
    """Get assemblies (active only by default)."""
    db: Session = SessionLocal()
    try:
        try:
            return _sql_list_assemblies(db, include_inactive=include_inactive)
        except ProgrammingError as exc:
            db.rollback()
            if _is_missing_is_active_column(exc):
                _invalidate_db_column_cache("assembly", "is_active")
                return _sql_list_assemblies(db, include_inactive=include_inactive)
            raise
    finally:
        db.close()


@app.post("/api/assemblies", response_model=AssemblyOut)
def create_assembly(payload: AssemblyCreate):
    """Create a new assembly, or update its name if assembly_no already exists."""
    db: Session = SessionLocal()
    try:
        existing = db.query(Assembly).filter(Assembly.assembly_no == payload.assembly_no).first()
        if existing:
            existing.assembly_name_en = payload.assembly_name_en
            if payload.assembly_name_local is not None:
                existing.assembly_name_local = payload.assembly_name_local
            db.commit()
            db.refresh(existing)
            return existing
        assembly = Assembly(
            assembly_no=payload.assembly_no,
            assembly_name_en=payload.assembly_name_en,
            assembly_name_local=payload.assembly_name_local,
        )
        db.add(assembly)
        db.commit()
        db.refresh(assembly)
        return assembly
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        db.close()


@app.get("/api/wards", response_model=List[WardOut])
def get_wards(
    assembly_no: int | None = None,
    include_inactive: bool = Query(False),
):
    """Get wards, optionally filtered by assembly_no (active only by default)."""
    db: Session = SessionLocal()
    try:
        try:
            return _sql_list_wards(db, assembly_no, include_inactive=include_inactive)
        except ProgrammingError as exc:
            db.rollback()
            if _is_missing_is_active_column(exc):
                _invalidate_db_column_cache("wards", "is_active")
                return _sql_list_wards(db, assembly_no, include_inactive=include_inactive)
            raise
    finally:
        db.close()


@app.post("/api/wards", response_model=WardOut)
def create_ward(payload: WardCreate):
    db: Session = SessionLocal()
    try:
        ward = Ward(
            ward_name_en=payload.ward_name_en,
            assembly_no=payload.assembly_no,
        )
        db.add(ward)
        db.commit()
        db.refresh(ward)
        return ward
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        db.close()


@app.get("/api/booths", response_model=List[BoothOut])
def get_booths(ward_id: int | None = None):
    """Get active booths with booth_no, optionally filtered by ward_id."""
    db: Session = SessionLocal()
    try:
        return _sql_list_booths(db, ward_id)
    finally:
        db.close()


@app.get("/api/booths/{booth_id}", response_model=BoothOut)
def get_booth(booth_id: int):
    """Get a specific booth by id"""
    db: Session = SessionLocal()
    try:
        booth = db.query(Booth).filter(Booth.id == booth_id).first()
        if not booth:
            raise HTTPException(status_code=404, detail="Booth not found")
        return booth
    finally:
        db.close()


@app.post("/api/booths", response_model=BoothOut)
def create_booth(payload: BoothCreate):
    """Create a new booth"""
    db: Session = SessionLocal()
    try:
        booth = Booth(
            ward_id=payload.ward_id,
            booth_no=payload.booth_no,
            booth_add_en=payload.booth_add_en,
            booth_add_local=payload.booth_add_local,
        )
        db.add(booth)
        db.commit()
        db.refresh(booth)
        return booth
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        db.close()


@app.get("/api/wards/{ward_name}/questions", response_model=List[QuestionOut])
def get_ward_questions(ward_name: str):
    db: Session = SessionLocal()
    try:
        ward = db.query(Ward).filter(Ward.ward_name_en == ward_name).first()
        if not ward:
            raise HTTPException(status_code=404, detail="Ward not found")
        return _ordered_ward_questions(db, ward.id)
    finally:
        db.close()


def _ordered_ward_questions(db: Session, ward_id: int) -> list[Question]:
    return (
        db.query(Question)
        .filter(Question.ward_id == ward_id)
        .order_by(Question.sort_order.asc().nullslast(), Question.id.asc())
        .all()
    )


@app.post("/api/wards/{ward_name}/questions")
def update_ward_questions(ward_name: str, questions: List[QuestionCreate]):
    db: Session = SessionLocal()
    try:
        ward = db.query(Ward).filter(Ward.ward_name_en == ward_name).first()
        if not ward:
            raise HTTPException(status_code=404, detail="Ward not found")
        
        db.query(Question).filter(Question.ward_id == ward.id).delete()
        
        for index, q in enumerate(questions, start=1):
            new_q = Question(
                ward_id=ward.id,
                text=q.text,
                options=q.options,
                sort_order=index,
            )
            db.add(new_q)
        
        db.commit()
        return {"message": "Questions updated successfully"}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        db.close()
@app.get("/api/voters/search", response_model=List[VoterSearch])
def search_voters(q: str, ward_id: int | None = None):
    """Search voters by name, EPIC, or mobile (1+ characters)."""
    query = (q or "").strip()
    if not query:
        return []

    db: Session = SessionLocal()
    try:
        available = _voter_table_columns(db)
        select_cols = [col for col in _VOTER_SEARCH_FIELDS if col in available]
        if "name_en" not in select_cols:
            select_cols = ["name_en"] + [c for c in select_cols if c != "name_en"]

        search_clauses = []
        if "name_en" in available:
            search_clauses.append("name_en ILIKE :pattern")
        if "epic" in available:
            search_clauses.append("epic ILIKE :pattern")
        if "mobile" in available:
            search_clauses.append("CAST(mobile AS TEXT) ILIKE :pattern")
        if "name_kannada" in available:
            search_clauses.append("name_kannada ILIKE :pattern")
        if not search_clauses:
            return []

        params: dict = {"pattern": f"%{query}%", "limit": 10}
        ward_clause = ""
        if ward_id and "ward_code" in available:
            ward_clause = """
                AND ward_code IN (
                    SELECT ward_code FROM wards WHERE id = :ward_id
                )
            """
            params["ward_id"] = ward_id

        rows = db.execute(
            text(
                f"""
                SELECT {", ".join(select_cols)}
                FROM voters
                WHERE ({' OR '.join(search_clauses)})
                {ward_clause}
                LIMIT :limit
                """
            ),
            params,
        ).mappings().all()

        results: list[VoterSearch] = []
        for row in rows:
            payload = {key: row.get(key) for key in select_cols}
            if payload.get("age") is not None:
                payload["age"] = str(payload["age"])
            if payload.get("sl_no") is not None and "sl" not in payload:
                payload["sl"] = str(payload["sl_no"])
            if payload.get("booth") is not None and "booth_no" not in payload:
                payload["booth_no"] = str(payload["booth"])
            results.append(
                VoterSearch(
                    name_en=str(payload.get("name_en") or ""),
                    epic=payload.get("epic"),
                    house=payload.get("house"),
                    name_kannada=payload.get("name_kannada"),
                    gender=payload.get("gender"),
                    age=payload.get("age"),
                    mobile=str(payload["mobile"]) if payload.get("mobile") is not None else None,
                    rel_eng=payload.get("rel_eng"),
                    rel_kannada=payload.get("rel_kannada"),
                    rel_type=payload.get("rel_type"),
                    ward_code=payload.get("ward_code"),
                    address_en=payload.get("address_en"),
                    address_local=payload.get("address_local"),
                    sl=str(payload["sl"]) if payload.get("sl") is not None else None,
                    booth_no=str(payload["booth_no"]) if payload.get("booth_no") is not None else None,
                    caste=payload.get("caste"),
                    religion=payload.get("religion"),
                    education=payload.get("education"),
                )
            )
        return results
    except Exception as exc:
        print(f"[voters/search] failed: {exc}")
        return []
    finally:
        db.close()
