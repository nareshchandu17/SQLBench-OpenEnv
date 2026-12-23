"""
auth.py

Authentication utilities for SQLBench-OpenEnv.
Provides JWT token management, password hashing, and user authentication.
"""

import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy.orm import Session

from database import get_db
from benchmark.models import User

# Configuration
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
ACCESS_TOKEN_EXPIRE_MINUTES = 30

# Password hashing
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# OAuth2 scheme
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a plain password against a hashed password."""
    return pwd_context.verify(plain_password, hashed_password)


def get_password_hash(password: str) -> str:
    """Hash a password for storing."""
    return pwd_context.hash(password)


def authenticate_user(db: Session, username: str, password: str) -> Optional[User]:
    """Authenticate a user by username and password."""
    user = db.query(User).filter(User.username == username).first()
    if not user:
        return None
    if not verify_password(password, user.hashed_password):
        return None
    return user


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """Create a JWT access token."""
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt


async def get_current_user(
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db)
) -> User:
    """Get the current authenticated user from JWT token."""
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
    except JWTError:
        raise credentials_exception
    
    user = db.query(User).filter(User.username == username).first()
    if user is None:
        raise credentials_exception
    
    return user


async def get_current_active_user(
    current_user: User = Depends(get_current_user)
) -> User:
    """Get current user and verify they are active."""
    if not current_user.is_active:
        raise HTTPException(status_code=400, detail="Inactive user")
    return current_user


async def get_current_admin_user(
    current_user: User = Depends(get_current_active_user)
) -> User:
    """Get current user and verify they are an admin."""
    if not current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required"
        )
    return current_user


def create_default_admin(db: Session) -> Optional[User]:
    """
    Create the default admin user, but ONLY when explicitly enabled via
    ALLOW_DEFAULT_ADMIN=true. Disabled by default: bootstrapping a known
    credential (admin/admin) is a security footgun in production.
    """
    if os.getenv("ALLOW_DEFAULT_ADMIN", "").lower() != "true":
        return None

    # Check if any users exist
    user_count = db.query(User).count()
    if user_count > 0:
        return None
    
    # Create default admin
    admin_user = User(
        email="admin@sqlbench.local",
        username="admin",
        hashed_password=get_password_hash("admin"),
        is_admin=True,
        is_active=True
    )
    
    db.add(admin_user)
    db.commit()
    db.refresh(admin_user)
    
    return admin_user
