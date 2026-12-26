import os
import re
import secrets
from datetime import datetime, timedelta
from typing import Union

import bcrypt
from dotenv import load_dotenv
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from pydantic import BaseModel
from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text, create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

from config import DATABASE_URL

load_dotenv()

# Configuration
SECRET_KEY = os.getenv("SECRET_KEY", "09d25e094faa6ca2556c818166b7a9563b93f7099f6f0f4caa6cf63b88e8d3e7")
ALGORITHM = "HS256"
APK_ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 30  # APK and other non-web clients keep 30 days
WEB_ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24  # website: 1 day for surveyors and non-platform admins
PLATFORM_ADMIN_WEB_ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 10  # website: 10 days for platform admin
ACCESS_TOKEN_EXPIRE_MINUTES = APK_ACCESS_TOKEN_EXPIRE_MINUTES

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")
oauth2_scheme_optional = OAuth2PasswordBearer(tokenUrl="token", auto_error=False)

LEGACY_PLATFORM_ADMIN_USERNAME = "admin"
RESPONSES_ADMIN_USERNAME = os.getenv("PLATFORM_ADMIN_USERNAME", "admin@iswot.io").strip().lower()

_LEGACY_DEFAULT_HASHES = {
    LEGACY_PLATFORM_ADMIN_USERNAME: "$2b$12$y5THdVd56K2gvIRMlwC5sOK.Am.HGbthUp0L1aPWnzcIP7c6HLT6u",
    "admin@iswot.io": "$2b$12$MX9SY/SK5YbA70fZXEy40O0HZaq6iYroJ7jakYWKlmSOi8dnifYPu",
}


def _env_truthy(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _legacy_platform_login_enabled() -> bool:
    return _env_truthy("PLATFORM_ADMIN_ENABLE_LEGACY", False)


def _platform_admin_password_hash(username: str) -> str:
    direct = os.getenv("PLATFORM_ADMIN_PASSWORD_HASH", "").strip()
    if direct:
        return direct
    plain = os.getenv("PLATFORM_ADMIN_PASSWORD", "").strip()
    if plain:
        return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    if _env_truthy("SURVEY_ALLOW_DEFAULT_PLATFORM_ADMIN", False):
        return _LEGACY_DEFAULT_HASHES.get(username, _LEGACY_DEFAULT_HASHES["admin@iswot.io"])
    print(
        "[auth] WARNING: Set PLATFORM_ADMIN_PASSWORD_HASH (recommended) or PLATFORM_ADMIN_PASSWORD "
        "in the server environment. Platform admin login is disabled until then.",
        flush=True,
    )
    # Stable placeholder — no known password matches until env is configured.
    return "$2b$12$N9qo8uLOickgx2ZMRZoMyeIjZAgcfl7p92ldGxad68LJZdL17lhWy"


def _build_fake_users_db() -> dict:
    primary = RESPONSES_ADMIN_USERNAME
    users = {
        primary: {
            "username": primary,
            "hashed_password": _platform_admin_password_hash(primary),
            "disabled": False,
        },
    }
    if _legacy_platform_login_enabled():
        users[LEGACY_PLATFORM_ADMIN_USERNAME] = {
            "username": LEGACY_PLATFORM_ADMIN_USERNAME,
            "hashed_password": _LEGACY_DEFAULT_HASHES[LEGACY_PLATFORM_ADMIN_USERNAME],
            "disabled": False,
        }
    return users


fake_users_db = _build_fake_users_db()


def platform_admin_usernames() -> frozenset[str]:
    names = {RESPONSES_ADMIN_USERNAME}
    if _legacy_platform_login_enabled():
        names.add(LEGACY_PLATFORM_ADMIN_USERNAME)
    return frozenset(names)


def _submit_blocked_usernames() -> frozenset[str]:
    return frozenset(platform_admin_usernames())


def is_responses_admin(username: str | None) -> bool:
    if not username:
        return False
    normalized = username.strip().lower()
    if normalized in platform_admin_usernames():
        return True
    row = get_survey_user_row(username)
    if row and getattr(row, "is_responses_admin", False):
        return bool(row.is_responses_admin)
    return False


def is_listable_surveyor_user(
    username: str | None,
    display_name: str | None = None,
    mobile: str | None = None,
) -> bool:
    """Survey users shown in admin Users tab (excludes admin accounts)."""
    if is_responses_admin(username):
        return False
    if is_blocked_surveyor_identity(display_name, mobile, username):
        return False
    if not username:
        return False
    normalized = username.strip().lower()
    if normalized in platform_admin_usernames():
        return False
    if normalized.startswith("admin@iswot"):
        return False
    if "admin_iswot" in normalized or normalized.startswith("surveyor_admin"):
        return False
    return True


def is_blocked_surveyor_identity(
    display_name: str | None,
    mobile: str | None = None,
    username: str | None = None,
) -> bool:
    """Block admin identities from surveyor sign-in and users list."""
    name = normalize_name(display_name or "")
    if name in {"admin", RESPONSES_ADMIN_USERNAME} or name.startswith("admin@iswot"):
        return True

    un = (username or "").strip().lower()
    if un in {"admin", RESPONSES_ADMIN_USERNAME} or un.startswith("admin@iswot"):
        return True
    if "admin_iswot" in un or un.startswith("surveyor_admin"):
        return True

    return False


def is_submit_blocked_username(username: str | None) -> bool:
    if not username:
        return False
    if is_responses_admin(username):
        return True
    normalized = username.strip().lower()
    return normalized in _submit_blocked_usernames() or normalized.startswith("admin@iswot")

auth_engine = create_engine(DATABASE_URL, echo=False, future=True)
AuthSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=auth_engine)
AuthBase = declarative_base()


class SurveyUser(AuthBase):
    __tablename__ = "survey_users"
    __table_args__ = {"schema": "survey"}

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(255), unique=True, index=True, nullable=False)
    hashed_password = Column(Text, nullable=False)
    display_name = Column(String(255), nullable=True)
    mobile = Column(String(32), nullable=True)
    disabled = Column(Boolean, default=False, nullable=False)
    is_responses_admin = Column(Boolean, default=False, nullable=False)
    assembly_scope_no = Column(Integer, nullable=True)
    admin_role = Column(String(32), default="assembly_admin", nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class SurveyAdminAssemblyScope(AuthBase):
    __tablename__ = "survey_admin_assembly_scopes"
    __table_args__ = {"schema": "survey"}

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, nullable=False, index=True)
    assembly_no = Column(Integer, nullable=False, index=True)

def verify_password(plain_password: str, hashed_password: str):
    return bcrypt.checkpw(plain_password.encode('utf-8'), hashed_password.encode('utf-8'))

class Token(BaseModel):
    access_token: str
    token_type: str

class TokenData(BaseModel):
    username: Union[str, None] = None

class User(BaseModel):
    username: str
    disabled: Union[bool, None] = None

class UserInDB(User):
    hashed_password: str


class UserProfile(BaseModel):
    username: str
    display_name: str
    mobile: str
    is_admin: bool
    assembly_scope_no: int | None = None
    assembly_scope_name: str | None = None
    is_platform_admin: bool = False
    admin_role: str = "surveyor"
    assembly_scope_nos: list[int] = []
    is_field_supervisor: bool = False
    field_record_view_mode: str = "full"


def resolve_display_name(username: str, display_name: str | None = None) -> str:
    if display_name and str(display_name).strip():
        return normalize_name(display_name)
    if "@" in username:
        local = username.split("@", 1)[0].strip()
        if local:
            return normalize_name(local)
    return normalize_name(username)


def resolve_mobile(mobile: str | None = None) -> str:
    return str(mobile or "").strip()


def normalize_mobile(value: str | None) -> str:
    return re.sub(r"\D", "", str(value or ""))


def normalize_name(value: str | None) -> str:
    return " ".join(str(value or "").strip().lower().split())


def is_platform_responses_admin(username: str | None) -> bool:
    if not username:
        return False
    normalized = username.strip().lower()
    return normalized in platform_admin_usernames()


def get_admin_role(username: str | None) -> str:
    if is_platform_responses_admin(username):
        return "platform"
    if not username:
        return "surveyor"
    row = get_survey_user_row(username)
    if row and getattr(row, "is_responses_admin", False):
        role = (getattr(row, "admin_role", None) or "assembly_admin").strip().lower()
        if role == "field_supervisor":
            return "field_supervisor"
        return "assembly_admin"
    return "surveyor"


def is_field_supervisor(username: str | None) -> bool:
    return get_admin_role(username) == "field_supervisor"


def can_delete_responses(username: str | None) -> bool:
    role = get_admin_role(username)
    return role in {"platform", "assembly_admin"}


def can_review_responses(username: str | None) -> bool:
    return can_delete_responses(username)


def can_download_csv(username: str | None) -> bool:
    return is_responses_admin(username) and not is_field_supervisor(username)


def can_configure_form_fields(username: str | None) -> bool:
    """Assembly/platform admins only (not field supervisors)."""
    return is_responses_admin(username) and not is_field_supervisor(username)


def field_record_view_mode(username: str | None) -> str:
    return "supervisor" if is_field_supervisor(username) else "full"


def get_admin_assembly_scope_nos(username: str | None) -> list[int] | None:
    """None = all assemblies; [] = no assemblies assigned."""
    if is_platform_responses_admin(username):
        return None
    if not username:
        return []
    row = get_survey_user_row(username)
    if not row or not getattr(row, "is_responses_admin", False):
        return []
    db = AuthSessionLocal()
    try:
        try:
            scope_rows = (
                db.query(SurveyAdminAssemblyScope)
                .filter(SurveyAdminAssemblyScope.user_id == row.id)
                .all()
            )
        except Exception as exc:
            print(f"[auth] survey_admin_assembly_scopes lookup failed: {exc}")
            scope_rows = []
        if scope_rows:
            return sorted({int(r.assembly_no) for r in scope_rows})
        if row.assembly_scope_no is not None:
            return [int(row.assembly_scope_no)]
        return []
    finally:
        db.close()


def set_admin_assembly_scopes(user_id: int, assembly_nos: list[int]) -> None:
    db = AuthSessionLocal()
    try:
        db.query(SurveyAdminAssemblyScope).filter(SurveyAdminAssemblyScope.user_id == user_id).delete()
        unique = sorted({int(n) for n in assembly_nos if n is not None})
        for asm_no in unique:
            db.add(SurveyAdminAssemblyScope(user_id=user_id, assembly_no=asm_no))
        row = db.query(SurveyUser).filter(SurveyUser.id == user_id).first()
        if row:
            row.assembly_scope_no = unique[0] if len(unique) == 1 else (unique[0] if unique else None)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def get_responses_admin_assembly_scope(username: str | None) -> int | None:
    """Backward compat: first scope or None when platform / unset."""
    if is_platform_responses_admin(username):
        return None
    scopes = get_admin_assembly_scope_nos(username)
    if scopes is None:
        return None
    if len(scopes) == 1:
        return scopes[0]
    return scopes[0] if scopes else None


def is_admin_username(username: str | None) -> bool:
    if is_responses_admin(username):
        return True
    if not username:
        return False
    normalized = username.strip().lower()
    if normalized in fake_users_db and normalized in platform_admin_usernames():
        return True
    return False


def build_user_profile(username: str, display_name: str | None = None, mobile: str | None = None) -> UserProfile:
    row = get_survey_user_row(username)
    scope_no = None
    scope_nos: list[int] = []
    admin_role = get_admin_role(username)
    if row and getattr(row, "is_responses_admin", False):
        loaded = get_admin_assembly_scope_nos(username)
        if loaded is not None:
            scope_nos = loaded
            scope_no = loaded[0] if len(loaded) == 1 else (loaded[0] if loaded else None)
        else:
            scope_no = None
    return UserProfile(
        username=username,
        display_name=resolve_display_name(username, display_name),
        mobile=resolve_mobile(mobile),
        is_admin=is_admin_username(username),
        assembly_scope_no=scope_no,
        assembly_scope_name=None,
        is_platform_admin=is_platform_responses_admin(username),
        admin_role=admin_role,
        assembly_scope_nos=scope_nos if scope_nos else ([] if is_responses_admin(username) and not is_platform_responses_admin(username) else []),
        is_field_supervisor=is_field_supervisor(username),
        field_record_view_mode=field_record_view_mode(username),
    )

def get_survey_user_row(username: str) -> SurveyUser | None:
    db = AuthSessionLocal()
    try:
        return db.query(SurveyUser).filter(SurveyUser.username == username).first()
    except Exception as e:
        print(f"[auth] survey_users lookup failed: {e}")
        return None
    finally:
        db.close()


def get_user_from_db(username: str):
    row = get_survey_user_row(username)
    if not row:
        return None
    return UserInDB(
        username=row.username,
        hashed_password=row.hashed_password,
        disabled=row.disabled,
    )


def get_user_profile(username: str) -> UserProfile | None:
    row = get_survey_user_row(username)
    if row:
        return build_user_profile(row.username, row.display_name, row.mobile)
    if username in fake_users_db:
        return build_user_profile(username)
    return None


def get_user(db, username: str):
    normalized = username.strip().lower()
    if normalized in db:
        user_dict = db[normalized]
        return UserInDB(**user_dict)
    user = get_user_from_db(normalized)
    if user:
        return user
    return None


def authenticate_user(db, username: str, password: str):
    user = get_user(db, username)
    if not user:
        return False
    if not verify_password(password, user.hashed_password):
        return False
    return user


def _user_in_db_from_row(row: SurveyUser) -> UserInDB:
    return UserInDB(
        username=row.username,
        hashed_password=row.hashed_password,
        disabled=row.disabled,
    )


def _surveyor_username(name_key: str, mobile_key: str) -> str:
    safe_name = re.sub(r"[^a-z0-9]+", "_", name_key).strip("_") or "surveyor"
    return f"surveyor_{safe_name}_{mobile_key}"


def get_or_create_surveyor(display_name: str, mobile: str) -> UserInDB | None:
    """Find surveyor by lowercase name + mobile, or create once on first sign-in."""
    name_key = normalize_name(display_name)
    mobile_key = normalize_mobile(mobile)
    if not name_key or len(mobile_key) < 10:
        return None
    if is_blocked_surveyor_identity(display_name, mobile):
        return None

    db = AuthSessionLocal()
    try:
        rows = db.query(SurveyUser).filter(SurveyUser.disabled == False).all()
        for row in rows:
            if getattr(row, "is_responses_admin", False):
                continue
            if is_responses_admin(row.username) or row.username == "admin":
                continue
            row_name = normalize_name(row.display_name or "")
            row_mobile = normalize_mobile(row.mobile or "")
            if row_name == name_key and row_mobile == mobile_key:
                return _user_in_db_from_row(row)

        username = _surveyor_username(name_key, mobile_key)
        if db.query(SurveyUser).filter(SurveyUser.username == username).first():
            username = f"{username}_{secrets.token_hex(3)}"

        hashed = bcrypt.hashpw(mobile_key.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
        row = SurveyUser(
            username=username,
            hashed_password=hashed,
            display_name=name_key,
            mobile=mobile_key,
            disabled=False,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return _user_in_db_from_row(row)
    except Exception as e:
        db.rollback()
        print(f"[auth] get_or_create_surveyor failed: {e}")
        return None
    finally:
        db.close()


def authenticate_surveyor(display_name: str, mobile: str) -> UserInDB | None:
    return get_or_create_surveyor(display_name, mobile)


def is_web_login_client(client: str | None) -> bool:
    return (client or "").strip().lower() == "web"


def access_token_expire_minutes(username: str | None, client: str | None = None) -> int:
    if not is_web_login_client(client):
        return APK_ACCESS_TOKEN_EXPIRE_MINUTES
    if is_platform_responses_admin(username):
        return PLATFORM_ADMIN_WEB_ACCESS_TOKEN_EXPIRE_MINUTES
    return WEB_ACCESS_TOKEN_EXPIRE_MINUTES


def create_access_token(data: dict, expires_delta: Union[timedelta, None] = None):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt

async def get_optional_user(token: str | None = Depends(oauth2_scheme_optional)):
    if not token:
        return None
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: str = payload.get("sub")
        if username is None:
            return None
        user = get_user(fake_users_db, username=username)
        if user is None or user.disabled:
            return None
        return user
    except JWTError:
        return None


async def get_current_user(token: str = Depends(oauth2_scheme)):
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: str = payload.get("sub")
        if username is None:
            raise credentials_exception
        token_data = TokenData(username=username)
    except JWTError:
        raise credentials_exception
    user = get_user(fake_users_db, username=token_data.username)
    if user is None or user.disabled:
        raise credentials_exception
    return user


async def require_responses_admin(current_user: User = Depends(get_current_user)) -> User:
    if not is_responses_admin(current_user.username):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Responses are only available to the admin account.",
        )
    return current_user
