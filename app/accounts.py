"""Account logic: signup, login, Google sign-in, sessions, password reset, push devices, account deletion.

No web framework in here, so it is easy to test: every function takes a Database and returns plain dicts or raises
AccountError (which carries the HTTP status and a message that is safe to show to the person).
"""
from __future__ import annotations

import hmac
import random
import re
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from app import db as dbmod
from app import google_id, security
from app.db import Database

RESET_CODE_TTL_S = 15 * 60
RESET_RESEND_COOLDOWN_S = 60
RESET_MAX_ATTEMPTS = 5
REFRESH_REUSE_GRACE_S = 10   # a retry of the same refresh call within this window is a glitch, not theft
MAX_SESSIONS_PER_USER = 20
MAX_DEVICES_PER_USER = 10

_BAD_CODE = "That code is incorrect or has expired. Request a new one and try again."
_BAD_LOGIN = "Incorrect email or password. If you signed up with Google, continue with Google or use Forgot password."
_SESSION_ENDED = "Your session has ended. Please log in again."
_PHONE_TAKEN = "This phone number is already registered with another account. Use a different number, or log in to that account."


class AccountError(Exception):
    def __init__(self, status: int, message: str, retry_after: Optional[int] = None):
        super().__init__(message)
        self.status, self.message, self.retry_after = status, message, retry_after


def _now() -> int:
    return int(time.time())


def _valid(fn: Callable[..., Any], *args: Any) -> Any:
    try:
        return fn(*args)
    except ValueError as error:
        raise AccountError(400, str(error)) from None
    except security.HashBusy as error:
        raise AccountError(503, str(error), retry_after=3) from None


def public_user(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "email": row["email"],
        "name": row["name"],
        "phone": row["phone"],
        "has_password": bool(row["password_hash"]),
        "has_google": bool(row["google_sub"]),
        "needs_phone": not row["phone"],
        "email_verified": bool(row.get("email_verified_at") or row["google_sub"]),
    }


def _issue_session(conn: Any, user: Dict[str, Any]) -> Dict[str, Any]:
    now = _now()
    access, expires_in = security.create_access_token(user["id"])
    refresh = security.new_refresh_token()
    conn.execute(
        "INSERT INTO refresh_tokens (token_hash, user_id, created_at, expires_at) VALUES (:h, :u, :c, :e)",
        {"h": security.hash_token(refresh), "u": user["id"], "c": now, "e": now + security.refresh_ttl_s()},
    )
    # Keep the newest sessions; the one just issued is never the one that gets dropped.
    conn.execute(
        "DELETE FROM refresh_tokens WHERE user_id = :u AND token_hash <> :h AND token_hash NOT IN "
        "(SELECT token_hash FROM refresh_tokens WHERE user_id = :u AND token_hash <> :h ORDER BY created_at DESC LIMIT :k)",
        {"u": user["id"], "h": security.hash_token(refresh), "k": MAX_SESSIONS_PER_USER - 1},
    )
    return {
        "access_token": access,
        "refresh_token": refresh,
        "token_type": "Bearer",
        "expires_in": expires_in,
        "user": public_user(user),
    }


def _purge_expired(conn: Any, now: int) -> None:
    """Housekeeping, run now and then on login so the tables never grow without bound."""
    if random.random() < 0.05:
        conn.execute("DELETE FROM refresh_tokens WHERE expires_at < :n", {"n": now})
        conn.execute("DELETE FROM reset_codes WHERE expires_at < :n", {"n": now})


# ---------- signup / login ----------

def signup(db: Database, email: str, password: str, name: str, phone: str) -> Dict[str, Any]:
    email = _valid(security.normalize_email, email)
    _valid(security.validate_password, password)
    name = _valid(security.clean_name, name)
    phone = _valid(security.normalize_phone, phone)
    password_hash = _valid(security.hash_password, password)
    user_id, now = str(uuid.uuid4()), _now()
    exists = AccountError(409, "An account with this email already exists. Log in, or use Forgot password.")
    taken = AccountError(409, _PHONE_TAKEN)
    try:
        with db.tx() as conn:
            if conn.one("SELECT id FROM users WHERE email = :e", {"e": email}):
                raise exists
            if conn.one("SELECT id FROM users WHERE phone = :p", {"p": phone}):
                raise taken
            conn.execute(
                "INSERT INTO users (id, email, name, phone, password_hash, created_at, updated_at, last_login_at) "
                "VALUES (:i, :e, :n, :p, :h, :t, :t, :t)",
                {"i": user_id, "e": email, "n": name, "p": phone, "h": password_hash, "t": now},
            )
            user = conn.one("SELECT * FROM users WHERE id = :i", {"i": user_id})
            return _issue_session(conn, user)
    except Exception as error:
        if dbmod.is_integrity_error(error):  # two signups for the same email or phone at the same moment
            with db.tx() as conn:
                same_email = conn.one("SELECT id FROM users WHERE email = :e", {"e": email})
            raise (exists if same_email else taken) from None
        raise


def login(db: Database, email: str, password: str) -> Dict[str, Any]:
    try:
        email = security.normalize_email(email)
    except ValueError:
        email = ""
    user = None
    if email:
        with db.tx() as conn:
            user = conn.one("SELECT * FROM users WHERE email = :e", {"e": email})
    stored = (user or {}).get("password_hash")
    # Always do one hash check, so "no such account" and "wrong password" take the same time.
    matches = _valid(security.verify_password, password, stored or security.dummy_hash())
    if not (user and stored and matches):
        raise AccountError(401, _BAD_LOGIN)
    now = _now()
    with db.tx() as conn:
        conn.execute("UPDATE users SET last_login_at = :n WHERE id = :i", {"n": now, "i": user["id"]})
        session = _issue_session(conn, user)
        _purge_expired(conn, now)
    return session


def google_login(
    db: Database,
    id_token: str,
    audiences: List[str],
    phone: Optional[str] = None,
    key_getter: Optional[Callable[[str], Any]] = None,
) -> Dict[str, Any]:
    try:
        google = google_id.verify_google_id_token(id_token, audiences, key_getter)
    except google_id.GoogleTokenError as error:
        raise AccountError(401, str(error)) from None
    phone_number = _valid(security.normalize_phone, phone) if phone else None
    now = _now()
    for attempt in (1, 2):
        try:
            with db.tx() as conn:
                is_new = False
                newly_verified = False
                user = conn.one("SELECT * FROM users WHERE google_sub = :s", {"s": google["sub"]})
                if user is None:
                    by_email = conn.one("SELECT * FROM users WHERE email = :e", {"e": google["email"]})
                    if by_email and by_email["google_sub"] and by_email["google_sub"] != google["sub"]:
                        raise AccountError(409, "This email is already linked to a different Google account.")
                    if by_email:  # same verified email: link Google to the existing account
                        if not by_email.get("email_verified_at") and not by_email["google_sub"]:
                            # Nobody proved they own this address, so whoever made the password may be a stranger:
                            # remove the password, the phone and every session before the real owner gets the account.
                            newly_verified = True
                            conn.execute("UPDATE users SET password_hash = NULL, phone = NULL WHERE id = :i", {"i": by_email["id"]})
                            for table in ("refresh_tokens", "reset_codes", "verify_codes", "devices"):
                                conn.execute(f"DELETE FROM {table} WHERE user_id = :u", {"u": by_email["id"]})
                        conn.execute(
                            "UPDATE users SET google_sub = :s, name = CASE WHEN name = '' THEN :n ELSE name END, "
                            "updated_at = :t WHERE id = :i",
                            {"s": google["sub"], "n": google["name"], "t": now, "i": by_email["id"]},
                        )
                        user_id = by_email["id"]
                    else:
                        user_id, is_new = str(uuid.uuid4()), True
                        conn.execute(
                            "INSERT INTO users (id, email, name, google_sub, created_at, updated_at) VALUES (:i, :e, :n, :s, :t, :t)",
                            {"i": user_id, "e": google["email"], "n": google["name"], "s": google["sub"], "t": now},
                        )
                else:
                    user_id = user["id"]
                conn.execute(
                    "UPDATE users SET email_verified_at = :t WHERE id = :i AND email_verified_at IS NULL AND email = :e",
                    {"t": now, "i": user_id, "e": google["email"]},
                )
                if phone_number:
                    current = conn.one("SELECT phone FROM users WHERE id = :i", {"i": user_id})
                    if current and not current["phone"] and conn.one(
                        "SELECT id FROM users WHERE phone = :p AND id <> :i", {"p": phone_number, "i": user_id}
                    ):
                        raise AccountError(409, _PHONE_TAKEN)
                    conn.execute(
                        "UPDATE users SET phone = :p, updated_at = :t WHERE id = :i AND phone IS NULL",
                        {"p": phone_number, "t": now, "i": user_id},
                    )
                conn.execute("UPDATE users SET last_login_at = :t WHERE id = :i", {"t": now, "i": user_id})
                user = conn.one("SELECT * FROM users WHERE id = :i", {"i": user_id})
                session = _issue_session(conn, user)
            return {**session, "is_new": is_new, "newly_verified": newly_verified}
        except Exception as error:
            if attempt == 1 and dbmod.is_integrity_error(error):  # another request created the same user first
                continue
            if phone_number and dbmod.is_integrity_error(error):
                raise AccountError(409, _PHONE_TAKEN) from None
            raise
    raise AccountError(500, "Something went wrong. Please try again.")  # unreachable; keeps type checkers calm


# ---------- sessions ----------

def refresh(db: Database, refresh_token: str) -> Dict[str, Any]:
    token_hash, now = security.hash_token(refresh_token or ""), _now()
    problem: Optional[AccountError] = None
    session: Dict[str, Any] = {}
    with db.tx() as conn:
        row = conn.one("SELECT * FROM refresh_tokens WHERE token_hash = :h", {"h": token_hash})
        if row is None or row["expires_at"] <= now:
            problem = AccountError(401, _SESSION_ENDED)
        elif row["revoked_at"] is not None:
            if now - row["revoked_at"] > REFRESH_REUSE_GRACE_S:
                # An already-used token came back much later: it may have been stolen, so end every session.
                conn.execute("DELETE FROM refresh_tokens WHERE user_id = :u", {"u": row["user_id"]})
            problem = AccountError(401, _SESSION_ENDED)
        else:
            user = conn.one("SELECT * FROM users WHERE id = :u", {"u": row["user_id"]})
            if user is None:
                problem = AccountError(401, _SESSION_ENDED)
            else:
                conn.execute("UPDATE refresh_tokens SET revoked_at = :n WHERE token_hash = :h", {"n": now, "h": token_hash})
                session = _issue_session(conn, user)
    if problem:  # raised after the block so the revoke above is committed, not rolled back
        raise problem
    return session


def logout(db: Database, refresh_token: str) -> None:
    with db.tx() as conn:
        conn.execute(
            "UPDATE refresh_tokens SET revoked_at = :n WHERE token_hash = :h AND revoked_at IS NULL",
            {"n": _now(), "h": security.hash_token(refresh_token or "")},
        )


# ---------- email verification ----------

def start_email_verification(db: Database, user_id: str) -> Optional[Tuple[str, str, str]]:
    """(email, name, code) when a code should be emailed; None if already verified or one was sent a moment ago."""
    now = _now()
    with db.tx() as conn:
        user = conn.one("SELECT * FROM users WHERE id = :i", {"i": user_id})
        if user is None:
            raise AccountError(401, _SESSION_ENDED)
        if public_user(user)["email_verified"]:
            return None
        existing = conn.one("SELECT created_at FROM verify_codes WHERE user_id = :u", {"u": user_id})
        if existing and now - existing["created_at"] < RESET_RESEND_COOLDOWN_S:
            return None
        code = security.new_reset_code()
        conn.execute(
            "INSERT INTO verify_codes (user_id, code_hash, created_at, expires_at, attempts) VALUES (:u, :h, :c, :e, 0) "
            "ON CONFLICT (user_id) DO UPDATE SET code_hash = excluded.code_hash, created_at = excluded.created_at, "
            "expires_at = excluded.expires_at, attempts = 0",
            {"u": user_id, "h": security.hash_reset_code(user_id, "verify:" + code), "c": now, "e": now + RESET_CODE_TTL_S},
        )
    return user["email"], user["name"], code


def finish_email_verification(db: Database, user_id: str, code: str) -> Dict[str, Any]:
    code, now, failed = (code or "").strip(), _now(), False
    with db.tx() as conn:
        user = conn.one("SELECT * FROM users WHERE id = :i", {"i": user_id})
        if user is None:
            raise AccountError(401, _SESSION_ENDED)
        if public_user(user)["email_verified"]:
            return public_user(user)
        row = conn.one("SELECT * FROM verify_codes WHERE user_id = :u", {"u": user_id})
        if row is None or row["expires_at"] <= now or row["attempts"] >= RESET_MAX_ATTEMPTS:
            failed = True
        elif not hmac.compare_digest(row["code_hash"], security.hash_reset_code(user_id, "verify:" + code)):
            conn.execute("UPDATE verify_codes SET attempts = attempts + 1 WHERE user_id = :u", {"u": user_id})
            failed = True
        else:
            conn.execute("UPDATE users SET email_verified_at = :t WHERE id = :u", {"t": now, "u": user_id})
            conn.execute("DELETE FROM verify_codes WHERE user_id = :u", {"u": user_id})
            user = conn.one("SELECT * FROM users WHERE id = :i", {"i": user_id})
    if failed:  # raised outside the block so the attempt count is saved
        raise AccountError(400, _BAD_CODE)
    return public_user(user)


# ---------- password reset ----------

def start_password_reset(db: Database, email: str) -> Optional[Tuple[str, str, str]]:
    """Returns (email, name, code) when a code should be emailed, otherwise None. The caller answers the same either way."""
    try:
        email = security.normalize_email(email)
    except ValueError:
        return None
    now = _now()
    with db.tx() as conn:
        user = conn.one("SELECT id, email, name FROM users WHERE email = :e", {"e": email})
        if user is None:
            return None
        existing = conn.one("SELECT created_at FROM reset_codes WHERE user_id = :u", {"u": user["id"]})
        if existing and now - existing["created_at"] < RESET_RESEND_COOLDOWN_S:
            return None
        code = security.new_reset_code()
        conn.execute(
            "INSERT INTO reset_codes (user_id, code_hash, created_at, expires_at, attempts) VALUES (:u, :h, :c, :e, 0) "
            "ON CONFLICT (user_id) DO UPDATE SET code_hash = excluded.code_hash, created_at = excluded.created_at, "
            "expires_at = excluded.expires_at, attempts = 0",
            {"u": user["id"], "h": security.hash_reset_code(user["id"], code), "c": now, "e": now + RESET_CODE_TTL_S},
        )
    return user["email"], user["name"], code


def finish_password_reset(db: Database, email: str, code: str, new_password: str) -> Dict[str, Any]:
    """Sets the new password and ends every session. Returns the user (for the 'password changed' email)."""
    try:
        email = security.normalize_email(email)
    except ValueError:
        raise AccountError(400, _BAD_CODE) from None
    code = (code or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        raise AccountError(400, "Enter the 6-digit code from the email.")
    _valid(security.validate_password, new_password)
    new_hash = _valid(security.hash_password, new_password)  # before the transaction: slow, and equal for every outcome
    now = _now()
    failed = False
    with db.tx() as conn:
        user = conn.one("SELECT * FROM users WHERE email = :e", {"e": email})
        row = conn.one("SELECT * FROM reset_codes WHERE user_id = :u", {"u": user["id"]}) if user else None
        if user is None or row is None:
            failed = True
        elif row["expires_at"] <= now or row["attempts"] >= RESET_MAX_ATTEMPTS:
            conn.execute("DELETE FROM reset_codes WHERE user_id = :u", {"u": user["id"]})
            failed = True
        elif not hmac.compare_digest(row["code_hash"], security.hash_reset_code(user["id"], code)):
            if row["attempts"] + 1 >= RESET_MAX_ATTEMPTS:
                conn.execute("DELETE FROM reset_codes WHERE user_id = :u", {"u": user["id"]})
            else:
                conn.execute("UPDATE reset_codes SET attempts = attempts + 1 WHERE user_id = :u", {"u": user["id"]})
            failed = True
        else:
            conn.execute("UPDATE users SET password_hash = :h, updated_at = :t, email_verified_at = COALESCE(email_verified_at, :t) WHERE id = :u", {"h": new_hash, "t": now, "u": user["id"]})
            conn.execute("DELETE FROM reset_codes WHERE user_id = :u", {"u": user["id"]})
            conn.execute("DELETE FROM refresh_tokens WHERE user_id = :u", {"u": user["id"]})
    if failed:  # raised after the block so the attempt counter is committed
        raise AccountError(400, _BAD_CODE)
    return user


# ---------- profile ----------

def get_user(db: Database, user_id: str) -> Dict[str, Any]:
    with db.tx() as conn:
        user = conn.one("SELECT * FROM users WHERE id = :i", {"i": user_id})
    if user is None:
        raise AccountError(401, _SESSION_ENDED)
    return public_user(user)


def update_profile(db: Database, user_id: str, name: Optional[str], phone: Optional[str]) -> Dict[str, Any]:
    if name is None and phone is None:
        raise AccountError(400, "Nothing to update.")
    changes: Dict[str, Any] = {"i": user_id, "t": _now()}
    sets = ["updated_at = :t"]
    if name is not None:
        changes["n"] = _valid(security.clean_name, name)
        sets.append("name = :n")
    if phone is not None:
        changes["p"] = _valid(security.normalize_phone, phone)
        sets.append("phone = :p")
    try:
        with db.tx() as conn:
            if phone is not None and conn.one(
                "SELECT id FROM users WHERE phone = :p AND id <> :i", {"p": changes["p"], "i": user_id}
            ):
                raise AccountError(409, _PHONE_TAKEN)
            if conn.execute(f"UPDATE users SET {', '.join(sets)} WHERE id = :i", changes) == 0:
                raise AccountError(401, _SESSION_ENDED)
            user = conn.one("SELECT * FROM users WHERE id = :i", {"i": user_id})
    except Exception as error:
        if phone is not None and dbmod.is_integrity_error(error):
            raise AccountError(409, _PHONE_TAKEN) from None
        raise
    return public_user(user)


def delete_account(db: Database, user_id: str) -> None:
    """Removes the account and everything stored for it (Google Play requires in-app account deletion)."""
    with db.tx() as conn:
        for table in ("refresh_tokens", "reset_codes", "verify_codes", "devices"):
            conn.execute(f"DELETE FROM {table} WHERE user_id = :u", {"u": user_id})
        conn.execute("DELETE FROM users WHERE id = :u", {"u": user_id})
    from app import feedback, notifications, quota

    feedback.purge_user(db, user_id)
    quota.purge_user(db, user_id)
    notifications.purge_user(db, user_id)


# ---------- push devices ----------

def register_device(db: Database, user_id: str, fcm_token: str, platform: str = "android", app_version: str = "") -> bool:
    """Saves (or refreshes) a push token. Returns True when this is the first device this person has registered."""
    now = _now()
    version = (app_version or "").strip()[:32] or None
    with db.tx() as conn:
        first = conn.one("SELECT 1 AS x FROM devices WHERE user_id = :u", {"u": user_id}) is None
        conn.execute(
            "INSERT INTO devices (fcm_token, user_id, platform, created_at, updated_at, app_version, last_seen_at) VALUES (:f, :u, :p, :t, :t, :v, :t) "
            "ON CONFLICT (fcm_token) DO UPDATE SET user_id = excluded.user_id, platform = excluded.platform, updated_at = excluded.updated_at, "
            "app_version = COALESCE(excluded.app_version, devices.app_version), last_seen_at = excluded.last_seen_at",
            {"f": fcm_token, "u": user_id, "p": platform, "t": now, "v": version},
        )
        conn.execute(
            "DELETE FROM devices WHERE user_id = :u AND fcm_token <> :f AND fcm_token NOT IN "
            "(SELECT fcm_token FROM devices WHERE user_id = :u AND fcm_token <> :f ORDER BY updated_at DESC LIMIT :k)",
            {"u": user_id, "f": fcm_token, "k": MAX_DEVICES_PER_USER - 1},
        )
    return first


def unregister_device(db: Database, user_id: str, fcm_token: str) -> None:
    with db.tx() as conn:
        conn.execute("DELETE FROM devices WHERE fcm_token = :f AND user_id = :u", {"f": fcm_token, "u": user_id})


def device_tokens(db: Database, user_id: str) -> List[str]:
    with db.tx() as conn:
        return [row["fcm_token"] for row in conn.all("SELECT fcm_token FROM devices WHERE user_id = :u", {"u": user_id})]


def drop_devices(db: Database, tokens: List[str]) -> None:
    """Forget tokens Firebase says are no longer valid (app uninstalled, data cleared)."""
    with db.tx() as conn:
        for token in tokens:
            conn.execute("DELETE FROM devices WHERE fcm_token = :f", {"f": token})


def find_user(db: Database, user_id: Optional[str] = None, email: Optional[str] = None) -> Optional[Dict[str, Any]]:
    with db.tx() as conn:
        if user_id:
            return conn.one("SELECT * FROM users WHERE id = :i", {"i": user_id})
        if email:
            try:
                return conn.one("SELECT * FROM users WHERE email = :e", {"e": security.normalize_email(email)})
            except ValueError:
                return None
    return None
