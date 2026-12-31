"""HTTP routes for accounts (/v1/auth/...) and the operator push endpoint (/v1/admin/push).

Thin on purpose: validation and rate limits here, everything else in app/accounts.py.
The app only needs the server address. It reads the Google client ID and the Firebase settings from GET /v1/auth/config.
"""
from __future__ import annotations

import hmac
import logging
import os
from typing import Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app import accounts, mail, push, quota, security
from app import db as dbmod
from app import limits
from app.accounts import AccountError

logger = logging.getLogger("akzsa.auth")
router = APIRouter(prefix="/v1/auth", tags=["accounts"])
admin_router = APIRouter(tags=["admin"])


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return default


AUTH_IP = limits.SlidingWindowLimiter(_int_env("AKZSA_RATE_AUTH_PER_MIN_IP", 30), 60)
LOGIN_EMAIL = limits.SlidingWindowLimiter(10, 900)
FORGOT_IP = limits.SlidingWindowLimiter(10, 3600)
FORGOT_EMAIL = limits.SlidingWindowLimiter(3, 3600)
RESET_IP = limits.SlidingWindowLimiter(20, 900)
RESET_EMAIL = limits.SlidingWindowLimiter(10, 900)
ADMIN_IP = limits.SlidingWindowLimiter(30, 60)


def reset_limiters() -> None:
    """For tests."""
    for limiter in (AUTH_IP, LOGIN_EMAIL, FORGOT_IP, FORGOT_EMAIL, RESET_IP, RESET_EMAIL, ADMIN_IP, VERIFY_USER, VERIFY_TRY):
        limiter.reset()


def _is_production() -> bool:
    return os.getenv("AKZSA_ENV", "development").strip().lower() == "production"


def _ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _throttle(limiter: limits.SlidingWindowLimiter, key: str) -> None:
    allowed, wait = limiter.check(key)
    if not allowed:
        raise AccountError(429, "Too many attempts. Please wait a moment and try again.", retry_after=wait)


def _google_audiences() -> List[str]:
    return [part.strip() for part in os.getenv("GOOGLE_WEB_CLIENT_ID", "").split(",") if part.strip()]


def accounts_ready() -> bool:
    if not security.jwt_configured():
        return False
    return bool(os.getenv("DATABASE_URL", "").strip()) or not _is_production()


def _database() -> dbmod.Database:
    if not security.jwt_configured():
        raise AccountError(503, "Accounts are not configured on the server.")
    try:
        return dbmod.get_database()
    except dbmod.DatabaseNotConfigured:
        raise AccountError(503, "Accounts are not configured on the server.") from None


def current_user_id(authorization: Optional[str] = Header(default=None)) -> str:
    _database()
    user_id = security.user_id_from_header(authorization or "")
    if not user_id:
        raise AccountError(401, "Please log in again.")
    return user_id


# ---------- request bodies ----------

class SignupIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=security.PASSWORD_MAX + 1)
    name: str = Field(default="", max_length=120)
    phone: str = Field(max_length=40)


class LoginIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=security.PASSWORD_MAX + 1)


class GoogleIn(BaseModel):
    id_token: str = Field(min_length=20, max_length=4096)
    phone: Optional[str] = Field(default=None, max_length=40)


class RefreshIn(BaseModel):
    refresh_token: str = Field(min_length=20, max_length=256)


class ForgotIn(BaseModel):
    email: str = Field(max_length=254)


class ResetIn(BaseModel):
    email: str = Field(max_length=254)
    code: str = Field(max_length=12)
    new_password: str = Field(max_length=security.PASSWORD_MAX + 1)


class ProfileIn(BaseModel):
    name: Optional[str] = Field(default=None, max_length=120)
    phone: Optional[str] = Field(default=None, max_length=40)


class DeviceIn(BaseModel):
    fcm_token: str = Field(min_length=20, max_length=4096)
    platform: str = Field(default="android", max_length=16)
    app_version: str = Field(default="", max_length=32)


class PushIn(BaseModel):
    email: Optional[str] = Field(default=None, max_length=254)
    user_id: Optional[str] = Field(default=None, max_length=64)
    title: str = Field(min_length=1, max_length=100)
    body: str = Field(min_length=1, max_length=500)
    data: Dict[str, str] = Field(default_factory=dict)


# ---------- public ----------

@router.get("/config")
def auth_config() -> dict:
    """Everything the app needs to know besides the server address. No login needed."""
    audiences = _google_audiences()
    return {
        "accounts_enabled": accounts_ready(),
        "google_web_client_id": audiences[0] if audiences else None,
        "firebase": push.public_firebase_config(),
        "password_min_length": security.PASSWORD_MIN,
    }


@router.post("/signup")
def signup(body: SignupIn, request: Request) -> dict:
    database = _database()
    _throttle(AUTH_IP, _ip(request))
    session = accounts.signup(database, body.email, body.password, body.name, body.phone)
    # The free trial starts only when the person claims it (see /trial).
    return session


@router.post("/login")
def login(body: LoginIn, request: Request) -> dict:
    database = _database()
    _throttle(AUTH_IP, _ip(request))
    _throttle(LOGIN_EMAIL, body.email.strip().lower())
    return accounts.login(database, body.email, body.password)


@router.post("/google")
def google(body: GoogleIn, request: Request) -> dict:
    database = _database()
    _throttle(AUTH_IP, _ip(request))
    session = accounts.google_login(database, body.id_token, _google_audiences(), body.phone)
    session.pop("newly_verified", None)
    return session


@router.post("/refresh")
def refresh(body: RefreshIn, request: Request) -> dict:
    database = _database()
    _throttle(AUTH_IP, _ip(request))
    return accounts.refresh(database, body.refresh_token)


@router.post("/logout")
def logout(body: RefreshIn) -> dict:
    accounts.logout(_database(), body.refresh_token)
    return {"ok": True}


# ---------- email verification ----------

VERIFY_USER = limits.SlidingWindowLimiter(5, 3600)
VERIFY_TRY = limits.SlidingWindowLimiter(15, 900)


class VerifyIn(BaseModel):
    code: str = Field(min_length=6, max_length=12)


def _send_verify_email(to: str, name: str, code: str) -> None:
    try:
        if not mail.send_email(to, *mail.verify_code_email(name, code)) and not _is_production():
            logger.info("DEV ONLY: verification code for %s is %s", to, code)
    except Exception as error:
        logger.warning("verification email failed: %s", type(error).__name__)


@router.post("/verify/send")
def verify_send(background: BackgroundTasks, user_id: str = Depends(current_user_id)) -> dict:
    _throttle(VERIFY_USER, user_id)
    result = accounts.start_email_verification(_database(), user_id)
    if result:
        background.add_task(_send_verify_email, *result)
    return {"ok": True, "message": "We sent a 6-digit code to your email. It works for 15 minutes."}


@router.post("/verify")
def verify(body: VerifyIn, user_id: str = Depends(current_user_id)) -> dict:
    _throttle(VERIFY_TRY, user_id)
    user = accounts.finish_email_verification(_database(), user_id, body.code)
    return {"ok": True, "user": user}


# ---------- free trial ----------

@router.post("/trial")
def claim_trial(user_id: str = Depends(current_user_id)) -> dict:
    with _database().tx() as conn:
        row = conn.one("SELECT * FROM users WHERE id = :i", {"i": user_id})
    if row is None:
        raise AccountError(401, "Please log in again.")
    user = accounts.public_user(row)
    if not user["email_verified"]:
        raise AccountError(403, "Verify your email first.")
    if not user["phone"]:
        raise AccountError(403, "Add your phone number first.")
    expires = quota.start_trial(user_id, user["email"], user["phone"]) if quota.trial_available(user_id) else 0
    if not expires:
        raise AccountError(409, "The free trial has already been used for this account.")
    return {"ok": True, "expires_at": expires}


# ---------- password reset ----------

def _send_reset_email(email: str) -> None:
    try:
        result = accounts.start_password_reset(dbmod.get_database(), email)
        if result is None:
            return
        to, name, code = result
        if not mail.send_email(to, *mail.reset_code_email(name, code)) and not _is_production():
            logger.info("DEV ONLY: reset code for %s is %s", to, code)
    except Exception as error:
        logger.warning("password reset email failed: %s", type(error).__name__)


def _send_password_changed_email(email: str, name: str) -> None:
    try:
        mail.send_email(email, *mail.password_changed_email(name))
    except Exception as error:
        logger.warning("password changed email failed: %s", type(error).__name__)


@router.post("/forgot")
def forgot(body: ForgotIn, request: Request, background: BackgroundTasks) -> dict:
    """Always answers the same, whether or not the email has an account, so it cannot be used to look people up."""
    _database()
    try:
        email = security.normalize_email(body.email)
    except ValueError as error:
        raise AccountError(400, str(error)) from None
    _throttle(AUTH_IP, _ip(request))
    ip_ok, _ = FORGOT_IP.check(_ip(request))
    email_ok, _ = FORGOT_EMAIL.check(email)
    if ip_ok and email_ok:
        background.add_task(_send_reset_email, email)
    return {"ok": True, "message": "If an account exists for that email, we sent a 6-digit code. It works for 15 minutes."}


@router.post("/reset")
def reset(body: ResetIn, request: Request, background: BackgroundTasks) -> dict:
    database = _database()
    _throttle(RESET_IP, _ip(request))
    _throttle(RESET_EMAIL, body.email.strip().lower())
    user = accounts.finish_password_reset(database, body.email, body.code, body.new_password)
    background.add_task(_send_password_changed_email, user["email"], user["name"])
    return {"ok": True, "message": "Password changed. Log in with your new password."}


# ---------- signed-in user ----------

@router.get("/me")
def me(user_id: str = Depends(current_user_id)) -> dict:
    return {"user": accounts.get_user(_database(), user_id)}


@router.patch("/me")
def update_me(body: ProfileIn, user_id: str = Depends(current_user_id)) -> dict:
    return {"user": accounts.update_profile(_database(), user_id, body.name, body.phone)}


@router.delete("/me")
def delete_me(user_id: str = Depends(current_user_id)) -> dict:
    accounts.delete_account(_database(), user_id)
    return {"ok": True}


@router.post("/devices")
def add_device(body: DeviceIn, user_id: str = Depends(current_user_id)) -> dict:
    platform = body.platform.strip().lower() or "android"
    first = accounts.register_device(_database(), user_id, body.fcm_token.strip(), platform, body.app_version)
    if first:
        from app import notifications

        notifications.welcome(user_id)      # once per person; never raises
    return {"ok": True}


@router.post("/devices/unregister")
def remove_device(body: DeviceIn, user_id: str = Depends(current_user_id)) -> dict:
    accounts.unregister_device(_database(), user_id, body.fcm_token.strip())
    return {"ok": True}


# ---------- operator ----------

@admin_router.post("/v1/admin/push")
def admin_push(body: PushIn, request: Request, x_admin_key: Optional[str] = Header(default=None)) -> dict:
    """Send a push to one person. Off (404) unless AKZSA_ADMIN_KEY is set to a long random value."""
    expected = os.getenv("AKZSA_ADMIN_KEY", "").strip()
    if len(expected) < 24:
        raise AccountError(404, "Not found.")
    _throttle(ADMIN_IP, _ip(request))
    if not hmac.compare_digest((x_admin_key or "").encode("utf-8"), expected.encode("utf-8")):
        raise AccountError(401, "Invalid admin key.")
    if not (body.user_id or body.email):
        raise AccountError(400, "Give an email or a user_id.")
    if not push.get_client().configured:
        raise AccountError(503, "Push is not configured (FIREBASE_SERVICE_ACCOUNT_JSON).")
    database = _database()
    user = accounts.find_user(database, user_id=body.user_id, email=body.email)
    if user is None:
        raise AccountError(404, "No such user.")
    return push.notify_user(database, user["id"], body.title, body.body, body.data)


def install(app: FastAPI) -> None:
    app.include_router(router)
    app.include_router(admin_router)

    @app.exception_handler(AccountError)
    async def _account_error(request: Request, error: AccountError) -> JSONResponse:
        headers: Dict[str, str] = {}
        if error.retry_after:
            headers["Retry-After"] = str(error.retry_after)
        if error.status == 401:
            headers["WWW-Authenticate"] = "Bearer"
        return JSONResponse(status_code=error.status, content={"detail": error.message}, headers=headers)
