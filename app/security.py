"""Auth: dashboard JWT login (+ optional static API key) and ElevenLabs tool bearer secret."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from datetime import timedelta
from typing import Optional

import jwt
from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_config
from .db import get_db, utcnow
from .models import User

ROLE_RANK = {"recruiter": 1, "manager": 2, "admin": 3}


# ---- passwords (PBKDF2, no extra dependency) -----------------------------------
def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 240_000)
    return f"pbkdf2${salt.hex()}${dk.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, salt, dk = stored.split("$")
        calc = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 240_000)
        return hmac.compare_digest(calc.hex(), dk)
    except ValueError:
        return False


# ---- JWT ------------------------------------------------------------------------
def make_token(user: User) -> str:
    c = get_config()
    return jwt.encode(
        {"sub": user.id, "role": user.role, "email": user.email, "exp": utcnow() + timedelta(minutes=c.jwt_ttl_minutes)},
        c.secret_key, algorithm="HS256")


class Principal:
    def __init__(self, ident: str, role: str, email: str, recruiter_id: Optional[str] = None):
        self.id, self.role, self.email, self.recruiter_id = ident, role, email, recruiter_id

    @property
    def actor(self) -> str:
        return self.email


def current_principal(
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
) -> Principal:
    c = get_config()
    if x_api_key and c.admin_api_key and secrets.compare_digest(x_api_key, c.admin_api_key):
        return Principal("api-key", "admin", "api-key")
    if authorization and authorization.lower().startswith("bearer "):
        try:
            claims = jwt.decode(authorization[7:], c.secret_key, algorithms=["HS256"])
        except jwt.PyJWTError:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")
        user = db.get(User, claims["sub"])
        if not user or not user.active:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "User disabled")
        return Principal(user.id, user.role, user.email, user.recruiter_id)
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required")


def require(min_role: str):
    def dep(p: Principal = Depends(current_principal)) -> Principal:
        if ROLE_RANK[p.role] < ROLE_RANK[min_role]:
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"Requires role {min_role} or higher")
        return p
    return dep


# ---- ElevenLabs tool calls ---------------------------------------------------------
def tool_auth(authorization: Optional[str] = Header(default=None), x_aria_tool_secret: Optional[str] = Header(default=None)) -> None:
    secret = get_config().tools_shared_secret
    if not secret:
        if get_config().is_prod:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "TOOLS_SHARED_SECRET not configured")
        return  # open in dev so curl/tests work
    supplied = x_aria_tool_secret or (authorization[7:] if authorization and authorization.lower().startswith("bearer ") else "")
    if not supplied or not secrets.compare_digest(supplied, secret):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Bad tool secret")
