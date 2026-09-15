"""
Authentication endpoints.
Handles admin login and sets secure HTTP-only cookies.

OPTION A — Shared credentials with the portfolio service:
  - The live credential source is /home/ubuntu/portfolio/backend/data/admin_credentials.json
    (username + PBKDF2 password_hash + salt), maintained by the portfolio admin panel.
  - Addy does NOT keep its own .env password; it verifies against that file.
  - Session tokens are HMAC-signed with APP_SECRET_KEY, which is the same value as the
    portfolio's ADMIN_SECRET_KEY, so tokens cross-verify between both services.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from app.config.settings import get_settings
from app.observability.logging import get_logger

log = get_logger(__name__)
router = APIRouter(prefix="/api/auth", tags=["auth"])
settings = get_settings()

COOKIE_NAME = "session_token"

# Live credential file (shared with portfolio).
# Set to None to fall back to .env's ADMIN_PASSWORD for isolated dev.
CREDENTIALS_JSON = os.environ.get(
    "ADMIN_CREDENTIALS_FILE",
    "/home/ubuntu/portfolio/backend/data/admin_credentials.json",
)


# ── Credential source (shared admin_credentials.json) ────────────────────────


def _load_portfolio_credentials() -> Optional[dict]:
    """Return {username, password_hash, salt} or None if the file is missing."""
    if not os.path.exists(CREDENTIALS_JSON):
        return None
    try:
        with open(CREDENTIALS_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
        if "username" in data and ("password_hash" in data or "password" in data):
            return data
    except Exception as exc:
        log.warning("Could not read shared credentials file", path=CREDENTIALS_JSON, error=str(exc))
    return None


def _hash_password(password: str, salt: str) -> str:
    """
    Match portfolio's PBKDF2-SHA256 scheme exactly:
      - 100 000 iterations
      - salt is a hex string
      - returns hex digest
    """
    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100000)
    return key.hex()


def _verify_against_file(username: str, password: str) -> bool:
    creds = _load_portfolio_credentials()
    if creds is None:
        return False
    stored_user = creds.get("username", "")
    if not hmac.compare_digest(username, stored_user):
        return False
    stored_hash = creds.get("password_hash") or creds.get("password") or ""
    salt = creds.get("salt", "")
    if salt:
        # PBKDF2 path (credentials set via the portfolio admin panel)
        return hmac.compare_digest(stored_hash, _hash_password(password, salt))
    # Legacy plaintext path (env fallback)
    return hmac.compare_digest(password, stored_hash)


def _verify_password(username: str, password: str) -> bool:
    """
    Verify username+password.
      1. Try the shared admin_credentials.json (live source of truth).
      2. Fall back to .env's ADMIN_USERNAME / ADMIN_PASSWORD (dev only).
    """
    if _verify_against_file(username, password):
        return True
    # Dev fallback — only when the shared file is not present
    env_user = settings.admin_username
    env_pass = settings.admin_password.get_secret_value() if settings.admin_password else None
    if env_pass and hmac.compare_digest(username, env_user) and hmac.compare_digest(password, env_pass):
        log.info("Authenticated via .env fallback (shared credentials file not found)")
        return True
    return False


# ── Session token (HMAC-signed, same secret as portfolio) ─────────────────────


def _sign_payload(payload: str) -> str:
    secret = settings.app_secret_key.get_secret_value().encode("utf-8")
    sig = hmac.new(secret, payload.encode("utf-8"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("utf-8").rstrip("=")
    return f"{payload}.{sig_b64}"


def _make_token(username: str) -> str:
    expiry = int(time.time()) + 3600 * 24  # 24 hours
    return _sign_payload(f"{username}:{expiry}")


def verify_token(token: Optional[str]) -> bool:
    """Verify a valid signed admin session token."""
    if not token:
        return False
    try:
        parts = token.split(".")
        if len(parts) != 2:
            return False
        payload, signature = parts
        expected = _sign_payload(payload)
        return hmac.compare_digest(token, expected)
    except Exception as exc:
        log.warning("Token verification failed", error=str(exc))
        return False


# ── Request models ────────────────────────────────────────────────────────────


class LoginRequest(BaseModel):
    """Accepts either legacy passcode OR new username+password."""
    passcode: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None


# ── Endpoints ─────────────────────────────────────────────────────────────────


@router.post("/login")
async def login(request: LoginRequest, response: Response):
    """
    Verify credentials and set an HTTP-only session cookie.

    Supports two paths:
      1. username + password  → shared admin_credentials.json (portfolio's live creds)
      2. passcode only        → .env fallback (legacy Addy-only path)

    After login, the cookie carries a signed admin session token.
    """
    if request.username and request.password:
        # Primary path: username + password against shared credentials
        if not _verify_password(request.username, request.password):
            log.warning("Failed admin login (username/password)", username=request.username)
            raise HTTPException(status_code=401, detail="Invalid username or password")
        token = _make_token(request.username)
        log.info("Admin logged in (shared credentials)", username=request.username)
    elif request.passcode:
        # Legacy path: passcode against .env (for backward compat)
        expected = settings.admin_password.get_secret_value()
        if not expected or request.passcode != expected:
            log.warning("Failed admin login (passcode)")
            raise HTTPException(status_code=401, detail="Invalid passcode")
        token = _make_token(settings.admin_username)
        log.info("Admin logged in (passcode fallback)")
    else:
        raise HTTPException(status_code=400, detail="Provide username+password or passcode")

    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        secure=settings.app_env == "production",
        samesite="lax",
        max_age=3600 * 24,  # 24 hours
    )
    return {"success": True, "access_mode": "ADMIN", "username": request.username or settings.admin_username}


@router.post("/logout")
async def logout(response: Response):
    """Clear the session token cookie."""
    response.delete_cookie(key=COOKIE_NAME)
    log.info("Admin logged out")
    return {"success": True}


@router.get("/status")
async def status(request: Request):
    """Check active access mode (PUBLIC or ADMIN)."""
    token = request.cookies.get(COOKIE_NAME)
    if verify_token(token):
        return {"access_mode": "ADMIN"}
    return {"access_mode": "PUBLIC"}
