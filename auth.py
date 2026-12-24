"""
auth.py

Authentication & authorization utilities for SQLBench-OpenEnv.
Provides:
- Fail-closed JWT configuration and signing (with jti for revocation)
- bcrypt password hashing and verification (via passlib)
- Dual-mode auth: HttpOnly cookie (browser dashboard) + Bearer token (API clients)
- CSRF double-submit protection and Origin validation for cookie-authenticated writes
- Thread-safe token revocation store (in-memory; cleared on expiry)
- Thread-safe sliding-window login rate limiter
- Input validation helpers for usernames, emails, and passwords
- Error message sanitization helper (strips API keys and secrets)
- Secure one-time initial admin creation helper (used by CLI bootstrap)
"""

import hmac
import os
import re
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Deque, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy.orm import Session

from benchmark.models import LoginAttempt, RevokedToken, User
import database
from database import get_db

# ── Configuration ────────────────────────────────────────────────────────────
# Fail closed: a missing or weak SECRET_KEY must never fall back to a
# publicly known value outside of tests.
_ENV = (os.getenv("ENV") or os.getenv("ENVIRONMENT") or "development").lower()
_SECRET_KEY = os.getenv("SECRET_KEY", "")
if len(_SECRET_KEY) < 32:
    if _ENV == "test":
        SECRET_KEY = "test-only-insecure-secret-key-0123456789"
    else:
        raise RuntimeError(
            "SECRET_KEY is missing or shorter than 32 characters. "
            "Set a strong SECRET_KEY environment variable "
            "(e.g. `python -c \"import secrets; print(secrets.token_hex(32))\"`)."
        )
else:
    SECRET_KEY = _SECRET_KEY

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = max(1, int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "30")))

AUTH_COOKIE_NAME = "sqlbench_access_token"
CSRF_COOKIE_NAME = "sqlbench_csrf_token"
CSRF_HEADER_NAME = "X-CSRF-Token"

_raw_samesite = os.getenv("COOKIE_SAMESITE", "lax").lower()
COOKIE_SAMESITE = _raw_samesite if _raw_samesite in {"lax", "strict", "none"} else "lax"

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})


def get_env_name() -> str:
    """Return the normalized runtime environment name."""
    return (os.getenv("ENV") or os.getenv("ENVIRONMENT") or "development").lower()


def is_production() -> bool:
    """Return True when running in production mode."""
    return get_env_name() == "production"


def is_cookie_secure() -> bool:
    """
    Determine whether authentication cookies must carry the Secure flag.
    Defaults to True in production and False otherwise, with an explicit
    COOKIE_SECURE env override if needed (e.g. HTTPS staging or local TLS).
    """
    explicit = os.getenv("COOKIE_SECURE")
    if explicit is not None and explicit.strip() != "":
        return explicit.strip().lower() in {"1", "true", "yes", "on"}
    return is_production()


def get_allowed_origins() -> List[str]:
    """
    Return the explicit CORS / Origin allowlist from ALLOWED_ORIGINS.
    Defaults to localhost dev origins outside production; fails closed in production.
    """
    allowed = os.getenv("ALLOWED_ORIGINS", "")
    if allowed:
        return [o.strip().rstrip("/") for o in allowed.split(",") if o.strip()]
    if is_production():
        return []
    return ["http://localhost:3000", "http://localhost:7860"]


def get_user_role(user: User) -> str:
    """Return the canonical role string for a user ('admin' or 'user')."""
    return "admin" if user.is_admin else "user"


def serialize_user(user: User) -> Dict[str, object]:
    """Serialize a User ORM object without exposing password hashes or secrets."""
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "role": get_user_role(user),
        "is_admin": bool(user.is_admin),
        "is_active": bool(user.is_active),
        "last_login": user.last_login.isoformat() if user.last_login else None,
    }


# ── Password Hashing ─────────────────────────────────────────────────────────
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# OAuth2 scheme (auto_error=False so cookie auth can be checked as fallback)
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login", auto_error=False)


# ── Token Revocation Store (Database-Backed) ─────────────────────────────────
class TokenRevocationStore:
    """
    Database-backed JWT revocation store keyed by `jti` (`revoked_tokens` table).
    Survives process restarts and works across multiple application workers.
    Automatically prunes expired rows on write/read.
    """

    def revoke(self, jti: str, exp_timestamp: Optional[float] = None) -> None:
        if not jti:
            return
        now = time.time()
        expiry = (
            exp_timestamp
            if exp_timestamp and exp_timestamp > now
            else now + ACCESS_TOKEN_EXPIRE_MINUTES * 60
        )
        db = database.SessionLocal()
        try:
            db.query(RevokedToken).filter(RevokedToken.expires_at <= now).delete(synchronize_session=False)
            existing = db.query(RevokedToken).filter(RevokedToken.jti == jti).first()
            if existing is None:
                db.add(RevokedToken(jti=jti, expires_at=expiry))
            else:
                existing.expires_at = max(existing.expires_at, expiry)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def is_revoked(self, jti: Optional[str]) -> bool:
        if not jti:
            return False
        now = time.time()
        db = database.SessionLocal()
        try:
            db.query(RevokedToken).filter(RevokedToken.expires_at <= now).delete(synchronize_session=False)
            found = db.query(RevokedToken.jti).filter(RevokedToken.jti == jti).first() is not None
            db.commit()
            return found
        except Exception:
            db.rollback()
            # Fail closed on DB errors? Preserve availability only when not revoked;
            # raise so unexpected DB failures are surfaced loudly.
            raise
        finally:
            db.close()

    def clear(self) -> None:
        db = database.SessionLocal()
        try:
            db.query(RevokedToken).delete(synchronize_session=False)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()


token_revocation_store = TokenRevocationStore()


# ── Login Rate Limiter (Database-Backed) ─────────────────────────────────────
class LoginRateLimiter:
    """
    Database-backed sliding-window rate limiter for login attempts
    (`login_attempts` table). Survives restarts and works across workers.
    """

    def __init__(
        self,
        max_attempts: int = 10,
        window_seconds: int = 60,
    ) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds

    def check(self, client_ip: str, username: str = "") -> Tuple[bool, int]:
        """
        Return (allowed, retry_after_seconds).
        Does not record an attempt; call `record_failure` when auth fails.
        """
        now = time.time()
        cutoff = now - self.window_seconds
        keys = [f"ip:{client_ip}"]
        if username:
            keys.append(f"ip_user:{client_ip}:{username.lower()}")

        db = database.SessionLocal()
        try:
            db.query(LoginAttempt).filter(LoginAttempt.attempted_at <= cutoff).delete(synchronize_session=False)
            for key in keys:
                rows = (
                    db.query(LoginAttempt.attempted_at)
                    .filter(LoginAttempt.rate_key == key, LoginAttempt.attempted_at > cutoff)
                    .order_by(LoginAttempt.attempted_at.asc())
                    .all()
                )
                if len(rows) >= self.max_attempts:
                    oldest = rows[0][0]
                    retry_after = max(1, int(self.window_seconds - (now - oldest)))
                    db.commit()
                    return False, retry_after
            db.commit()
            return True, 0
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def record_failure(self, client_ip: str, username: str = "") -> None:
        now = time.time()
        cutoff = now - self.window_seconds
        db = database.SessionLocal()
        try:
            db.query(LoginAttempt).filter(LoginAttempt.attempted_at <= cutoff).delete(synchronize_session=False)
            db.add(LoginAttempt(rate_key=f"ip:{client_ip}", attempted_at=now))
            if username:
                db.add(LoginAttempt(rate_key=f"ip_user:{client_ip}:{username.lower()}", attempted_at=now))
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def reset_for(self, client_ip: str, username: str = "") -> None:
        if not username:
            return
        db = database.SessionLocal()
        try:
            db.query(LoginAttempt).filter(
                LoginAttempt.rate_key == f"ip_user:{client_ip}:{username.lower()}"
            ).delete(synchronize_session=False)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def clear(self) -> None:
        db = database.SessionLocal()
        try:
            db.query(LoginAttempt).delete(synchronize_session=False)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()


def _int_env(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except ValueError:
        return default


login_rate_limiter = LoginRateLimiter(
    max_attempts=_int_env("LOGIN_RATE_LIMIT_ATTEMPTS", 10),
    window_seconds=_int_env("LOGIN_RATE_LIMIT_WINDOW_SECONDS", 60),
)


# ── Input Validation ─────────────────────────────────────────────────────────
_USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def validate_username(username: str) -> str:
    """Validate and normalize a username."""
    cleaned = (username or "").strip()
    if not _USERNAME_RE.match(cleaned):
        raise ValueError(
            "Username must be 3-64 characters and contain only letters, "
            "numbers, dots, underscores, or hyphens."
        )
    return cleaned


def validate_email(email: str) -> str:
    """Validate and normalize an email address."""
    cleaned = (email or "").strip().lower()
    if len(cleaned) > 254 or not _EMAIL_RE.match(cleaned):
        raise ValueError("Please provide a valid email address.")
    return cleaned


def validate_password_strength(password: str) -> str:
    """Validate password length and bcrypt byte-length constraint."""
    if not password or len(password) < 8:
        raise ValueError("Password must be at least 8 characters long.")
    if len(password.encode("utf-8")) > 72:
        raise ValueError("Password must not exceed 72 bytes.")
    return password


# ── Error Message Sanitization ───────────────────────────────────────────────
_SECRET_PATTERNS = [
    re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"(api[_-]?key\s*[:=]\s*['\"]?)([^\s'\";,]+)", re.IGNORECASE),
    re.compile(r"(secret[_-]?key\s*[:=]\s*['\"]?)([^\s'\";,]+)", re.IGNORECASE),
    re.compile(r"(password\s*[:=]\s*['\"]?)([^\s'\";,]+)", re.IGNORECASE),
    re.compile(r"(token\s*[:=]\s*['\"]?)([^\s'\";,]+)", re.IGNORECASE),
]

_SENSITIVE_ENV_VARS = (
    "OPENROUTER_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "SECRET_KEY",
    "DATABASE_URL",
)


def sanitize_error_message(message: str, max_length: int = 300) -> str:
    """
    Strip potential secrets, API keys, bearer tokens, and environment variable
    values from an error message before storing or returning it to clients.
    """
    if not message:
        return "An internal error occurred"

    sanitized = str(message)

    # Redact literal values of known sensitive env vars if present
    for env_name in _SENSITIVE_ENV_VARS:
        val = os.getenv(env_name, "")
        if val and len(val) >= 6 and val in sanitized:
            sanitized = sanitized.replace(val, "[REDACTED]")

    # Redact common secret patterns
    sanitized = _SECRET_PATTERNS[0].sub(r"\1[REDACTED]", sanitized)
    sanitized = _SECRET_PATTERNS[1].sub("[REDACTED]", sanitized)
    for pattern in _SECRET_PATTERNS[2:]:
        sanitized = pattern.sub(r"\1[REDACTED]", sanitized)

    # Strip multi-line tracebacks / keep single concise line
    sanitized = " ".join(sanitized.splitlines()).strip()
    if len(sanitized) > max_length:
        sanitized = sanitized[:max_length] + "..."
    return sanitized or "An internal error occurred"


# ── Password & Token Helpers ─────────────────────────────────────────────────
def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a plain password against a hashed password."""
    try:
        return pwd_context.verify(plain_password, hashed_password)
    except Exception:
        return False


def get_password_hash(password: str) -> str:
    """Hash a password for storing."""
    return pwd_context.hash(password)


def authenticate_user(db: Session, username: str, password: str) -> Optional[User]:
    """Authenticate a user by username and password."""
    if not username or not password:
        return None
    user = db.query(User).filter(User.username == username).first()
    if not user:
        return None
    if not verify_password(password, user.hashed_password):
        return None
    return user


def create_access_token(
    data: dict,
    expires_delta: Optional[timedelta] = None,
) -> str:
    """Create a signed JWT access token with unique jti and expiration."""
    to_encode = data.copy()
    now = datetime.now(timezone.utc)
    if expires_delta:
        expire = now + expires_delta
    else:
        expire = now + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({
        "exp": expire,
        "iat": now,
        "jti": str(uuid.uuid4()),
    })
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def generate_csrf_token() -> str:
    """Generate a cryptographically secure CSRF token."""
    return secrets.token_urlsafe(32)


def set_auth_cookies(response: Response, access_token: str, csrf_token: str) -> None:
    """Attach HttpOnly access token cookie and readable CSRF cookie."""
    max_age = ACCESS_TOKEN_EXPIRE_MINUTES * 60
    secure = is_cookie_secure()
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=access_token,
        httponly=True,
        secure=secure,
        samesite=COOKIE_SAMESITE,
        max_age=max_age,
        path="/",
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        httponly=False,
        secure=secure,
        samesite=COOKIE_SAMESITE,
        max_age=max_age,
        path="/",
    )


def clear_auth_cookies(response: Response) -> None:
    """Clear authentication and CSRF cookies on logout."""
    secure = is_cookie_secure()
    response.delete_cookie(
        key=AUTH_COOKIE_NAME,
        httponly=True,
        secure=secure,
        samesite=COOKIE_SAMESITE,
        path="/",
    )
    response.delete_cookie(
        key=CSRF_COOKIE_NAME,
        httponly=False,
        secure=secure,
        samesite=COOKIE_SAMESITE,
        path="/",
    )


def extract_token_from_request(
    request: Request,
    bearer_token: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """
    Extract JWT from either Authorization Bearer header or HttpOnly cookie.
    Returns (token, source) where source is 'bearer', 'cookie', or None.
    """
    if bearer_token:
        return bearer_token, "bearer"
    auth_header = request.headers.get("authorization")
    if auth_header and auth_header.lower().startswith("bearer "):
        candidate = auth_header[7:].strip()
        if candidate:
            return candidate, "bearer"
    cookie_token = request.cookies.get(AUTH_COOKIE_NAME)
    if cookie_token:
        return cookie_token, "cookie"
    return None, None


def _origin_matches_request_host(origin: str, request: Request) -> bool:
    """Return True if Origin matches the server's own Host header."""
    try:
        parsed_origin = urlparse(origin)
        host = request.headers.get("host", "")
        if not parsed_origin.netloc or not host:
            return False
        return parsed_origin.netloc.lower() == host.lower()
    except Exception:
        return False


def validate_origin_and_csrf(request: Request) -> None:
    """
    Protect cookie-authenticated state-changing requests against CSRF:
    1. If Origin (or Referer) is present, verify it matches ALLOWED_ORIGINS
       or the request's own Host.
    2. Enforce double-submit CSRF token header matching CSRF cookie.
    """
    allowed = {o.lower() for o in get_allowed_origins()}

    origin = request.headers.get("origin")
    if origin:
        normalized = origin.strip().rstrip("/").lower()
        if normalized not in allowed and not _origin_matches_request_host(origin, request):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Request origin is not allowed",
            )
    else:
        referer = request.headers.get("referer")
        if referer:
            parsed = urlparse(referer)
            referer_origin = f"{parsed.scheme}://{parsed.netloc}".lower() if parsed.scheme and parsed.netloc else ""
            if (
                referer_origin
                and referer_origin not in allowed
                and not _origin_matches_request_host(referer_origin, request)
            ):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Request origin is not allowed",
                )

    csrf_cookie = request.cookies.get(CSRF_COOKIE_NAME, "")
    csrf_header = request.headers.get(CSRF_HEADER_NAME, "")
    if not csrf_cookie or not csrf_header or not hmac.compare_digest(csrf_cookie, csrf_header):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing CSRF token",
        )


def revoke_token(token: Optional[str]) -> None:
    """Revoke a JWT token by adding its jti to the revocation store."""
    if not token:
        return
    try:
        payload = jwt.decode(
            token,
            SECRET_KEY,
            algorithms=[ALGORITHM],
            options={"verify_exp": False},
        )
        jti = payload.get("jti")
        exp = payload.get("exp")
        if jti:
            token_revocation_store.revoke(jti, float(exp) if exp is not None else None)
    except JWTError:
        # Invalid tokens cannot be authenticated anyway.
        pass


# ── FastAPI Dependencies ─────────────────────────────────────────────────────
async def get_current_user(
    request: Request,
    bearer_token: Optional[str] = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> User:
    """Get the current authenticated user from Bearer token or HttpOnly cookie."""
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    token, source = extract_token_from_request(request, bearer_token)
    if not token:
        raise credentials_exception

    if source == "cookie" and request.method.upper() not in SAFE_METHODS:
        validate_origin_and_csrf(request)

    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: Optional[str] = payload.get("sub")
        jti: Optional[str] = payload.get("jti")
        if not username:
            raise credentials_exception
        if token_revocation_store.is_revoked(jti):
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    user = db.query(User).filter(User.username == username).first()
    if user is None:
        raise credentials_exception

    return user


async def get_current_active_user(
    current_user: User = Depends(get_current_user),
) -> User:
    """Get current user and verify they are active."""
    if not current_user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Inactive user",
        )
    return current_user


async def get_current_admin_user(
    current_user: User = Depends(get_current_active_user),
) -> User:
    """Get current user and verify they are an admin."""
    if not current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )
    return current_user


# ── Admin Bootstrap Helpers ──────────────────────────────────────────────────
def create_initial_admin(
    db: Session,
    username: str,
    email: str,
    password: str,
) -> User:
    """
    Create the initial administrator account securely.
    Refuses to create a duplicate admin or overwrite existing users.
    Never logs passwords or hashes.
    """
    clean_username = validate_username(username)
    clean_email = validate_email(email)
    validate_password_strength(password)

    existing_admin = db.query(User).filter(User.is_admin.is_(True)).first()
    if existing_admin is not None:
        raise ValueError("An administrator account already exists.")

    if db.query(User).filter(User.username == clean_username).first():
        raise ValueError("Username is already registered.")

    if db.query(User).filter(User.email == clean_email).first():
        raise ValueError("Email is already registered.")

    admin_user = User(
        username=clean_username,
        email=clean_email,
        hashed_password=get_password_hash(password),
        is_admin=True,
        is_active=True,
    )
    try:
        db.add(admin_user)
        db.commit()
        db.refresh(admin_user)
        return admin_user
    except Exception:
        db.rollback()
        raise


def create_default_admin(db: Session) -> Optional[User]:
    """
    DEPRECATED: Disabled by default. Only runs when ALLOW_DEFAULT_ADMIN=true.
    Use `python bootstrap_admin.py` instead for secure first-admin setup.
    """
    if os.getenv("ALLOW_DEFAULT_ADMIN", "").lower() != "true":
        return None

    # Check if any users exist
    user_count = db.query(User).count()
    if user_count > 0:
        return None

    admin_user = User(
        email="admin@sqlbench.local",
        username="admin",
        hashed_password=get_password_hash("admin"),
        is_admin=True,
        is_active=True,
    )
    try:
        db.add(admin_user)
        db.commit()
        db.refresh(admin_user)
        return admin_user
    except Exception:
        db.rollback()
        raise
