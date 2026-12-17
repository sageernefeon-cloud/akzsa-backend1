"""Google Play subscriptions for AKZSA Pro.

The phone only ever sends a product id and a purchase token. The server asks Google what that token really is,
checks which account it belongs to, and keeps the answer in akzsa_play_purchases. quota.pro_until() reads that table,
so a cancelled, expired or revoked subscription stops giving Pro without touching Razorpay or admin-granted time.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import time
from datetime import datetime
from typing import Any, Dict, Optional
from urllib.parse import quote

import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app import auth_routes, limits, quota

logger = logging.getLogger("akzsa.play")

PRODUCT_ID = "akzsa_pro"
BASE_PLANS = {"monthly": "monthly", "yearly": "annual"}
_API = "https://androidpublisher.googleapis.com/androidpublisher/v3/applications"
_SCOPE = "https://www.googleapis.com/auth/androidpublisher"
_STATES = {
    "SUBSCRIPTION_STATE_ACTIVE": "active", "SUBSCRIPTION_STATE_IN_GRACE_PERIOD": "grace",
    "SUBSCRIPTION_STATE_CANCELED": "canceled", "SUBSCRIPTION_STATE_PENDING": "pending",
    "SUBSCRIPTION_STATE_ON_HOLD": "on_hold", "SUBSCRIPTION_STATE_PAUSED": "paused",
    "SUBSCRIPTION_STATE_EXPIRED": "expired",
}
LIMITER = limits.IpAndInstallLimiter(per_install=60, per_ip=300, window_s=600.0)
_token_cache: Dict[str, Any] = {"value": "", "until": 0.0}
router = APIRouter()


class PlayError(Exception):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def package_name() -> str:
    return os.getenv("GOOGLE_PLAY_PACKAGE", "").strip() or "com.nefeon.akzsa"


def _service_account() -> Optional[Dict[str, Any]]:
    """GOOGLE_PLAY_SERVICE_ACCOUNT_JSON holds the key file's JSON, or the path to that file."""
    raw = os.getenv("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw:
        return None
    try:
        if not raw.startswith("{"):
            with open(raw, encoding="utf-8") as handle:
                raw = handle.read()
        data = json.loads(raw)
        return data if data.get("client_email") and data.get("private_key") else None
    except (OSError, ValueError):
        logger.warning("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON could not be read")
        return None


def configured() -> bool:
    return _service_account() is not None


def info() -> Dict[str, Any]:
    """The `play` block of GET /v1/billing/plans."""
    ready = configured()
    # "available" and "package" are what the current app reads.
    return {"available": ready, "enabled": ready, "package": package_name(), "product_id": PRODUCT_ID, "base_plans": dict(BASE_PLANS)}


# ---------------------------------------------------------------- Google API (tests replace _google)

async def _access_token(client: httpx.AsyncClient) -> str:
    now = time.time()
    if _token_cache["value"] and _token_cache["until"] > now:
        return _token_cache["value"]
    account = _service_account()
    if account is None:
        raise PlayError("not configured")
    uri = account.get("token_uri") or "https://oauth2.googleapis.com/token"
    assertion = jwt.encode(
        {"iss": account["client_email"], "scope": _SCOPE, "aud": uri, "iat": int(now), "exp": int(now) + 3600},
        account["private_key"], algorithm="RS256")
    response = await client.post(uri, data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion})
    if response.status_code >= 400:
        raise PlayError("Google sign-in failed")       # our fault, not the purchase's: status stays 0
    body = response.json()
    _token_cache.update(value=body["access_token"], until=now + int(body.get("expires_in", 3600)) - 60)
    return _token_cache["value"]


async def _google(method: str, path: str) -> Dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=8.0)) as client:
            headers = {"Authorization": f"Bearer {await _access_token(client)}"}
            url = f"{_API}/{quote(package_name(), safe='.')}{path}"
            response = await client.request(method, url, headers=headers, json={} if method == "POST" else None)
        if response.status_code >= 400:
            raise PlayError(f"status {response.status_code}", response.status_code)
        return response.json() if response.content else {}
    except (httpx.HTTPError, ValueError, KeyError, jwt.PyJWTError) as error:
        raise PlayError(type(error).__name__)


# ---------------------------------------------------------------- storing what Google says

def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _epoch(value: str) -> int:
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except (ValueError, AttributeError):
        return 0


def _offer_row_id(conn: Any, base_plan: str, offer: str) -> Optional[str]:
    if not offer:
        return None
    row = conn.one("SELECT id FROM akzsa_offers WHERE play_offer_id = :o AND play_base_plan_id = :b ORDER BY active DESC, created_at DESC",
                   {"o": offer, "b": base_plan})
    return row["id"] if row else None


def _store(token: str, data: Dict[str, Any], caller: Optional[str], revoked: bool) -> Dict[str, Any]:
    """Saves Google's answer. `caller` is the signed-in user (None for a Google notification)."""
    from app import offers

    offers.database()                       # creates akzsa_offers before we read it
    item = next((i for i in data.get("lineItems") or [] if i.get("productId") == PRODUCT_ID), None)
    if item is None:
        raise HTTPException(status_code=400, detail="This purchase is not for AKZSA Pro.")
    state = "revoked" if revoked else _STATES.get(str(data.get("subscriptionState")), "expired")
    expires = _epoch(item.get("expiryTime", ""))
    details = item.get("offerDetails") or {}
    base_plan, offer = details.get("basePlanId") or "", details.get("offerId") or ""
    account = (data.get("externalAccountIdentifiers") or {}).get("obfuscatedExternalAccountId") or ""
    linked = data.get("linkedPurchaseToken") or ""
    key, now = _hash(token), int(time.time())
    with quota.database().tx() as conn:
        row = conn.one("SELECT user_id, state FROM akzsa_play_purchases WHERE token_hash = :h", {"h": key})
        old = conn.one("SELECT user_id FROM akzsa_play_purchases WHERE token_hash = :h", {"h": _hash(linked)}) if linked else None
        owner = row["user_id"] if row else account or (old["user_id"] if old else caller)
        if caller is not None and owner != caller:
            raise HTTPException(status_code=403, detail="This purchase belongs to another AKZSA account.")
        if not owner:
            return {"state": state, "user_id": "", "expires_at": expires, "first": False}
        conn.execute(
            "INSERT INTO akzsa_play_purchases (token_hash, user_id, base_plan, offer_id, state, expires_at, updated_at) "
            "VALUES (:h, :u, :b, :o, :s, :e, :t) ON CONFLICT (token_hash) DO UPDATE SET base_plan = excluded.base_plan, "
            "state = excluded.state, expires_at = excluded.expires_at, updated_at = excluded.updated_at",
            {"h": key, "u": owner, "b": base_plan, "o": _offer_row_id(conn, base_plan, offer), "s": state, "e": expires, "t": now})
        # A plan change issues a new token: the old one must stop counting once the new one is really paid.
        if linked and state in quota.PLAY_ENTITLED:
            conn.execute("UPDATE akzsa_play_purchases SET state = 'replaced', updated_at = :t WHERE token_hash = :h", {"h": _hash(linked), "t": now})
    first = state == "active" and (row is None or row["state"] == "pending")
    return {"state": state, "user_id": owner, "expires_at": expires, "first": first}


async def refresh(token: str, caller: Optional[str], revoked: bool = False) -> Dict[str, Any]:
    """Asks Google about a token, records it and acknowledges it. Raises PlayError or HTTPException."""
    safe = quote(token, safe="")
    data = await _google("GET", f"/purchases/subscriptionsv2/tokens/{safe}")
    result = await asyncio.to_thread(_store, token, data, caller, revoked)
    if (result["user_id"] and result["state"] in quota.PLAY_ENTITLED
            and data.get("acknowledgementState") == "ACKNOWLEDGEMENT_STATE_PENDING"):
        try:
            await _google("POST", f"/purchases/subscriptions/{PRODUCT_ID}/tokens/{safe}:acknowledge")
        except PlayError:
            logger.warning("could not acknowledge a Play purchase; the next check will retry")
    if result["first"]:
        from app import notifications

        await asyncio.to_thread(notifications.payment_success, result["user_id"], "play-" + _hash(token)[:24], result["expires_at"])
    return result


# ---------------------------------------------------------------- routes

class VerifyIn(BaseModel):
    product_id: str = Field(min_length=1, max_length=100)
    purchase_token: str = Field(min_length=10, max_length=2000)


@router.post("/v1/billing/play/verify")
async def verify(body: VerifyIn, request: Request, user_id: str = Depends(auth_routes.current_user_id)) -> Dict[str, Any]:
    if not configured():
        raise HTTPException(status_code=503, detail="Google Play payments are not available yet.")
    allowed, wait = LIMITER.check(user_id, request.client.host if request.client else "unknown")
    if not allowed:
        raise HTTPException(status_code=429, detail="Too many checks. Please wait a few minutes.", headers={"Retry-After": str(wait)})
    if body.product_id != PRODUCT_ID:
        raise HTTPException(status_code=400, detail="Unknown product.")
    try:
        result = await refresh(body.purchase_token, user_id)
    except PlayError as error:
        if error.status in (400, 404, 410):
            raise HTTPException(status_code=400, detail="Google Play does not recognise this purchase.")
        logger.warning("Play verification failed: %s", error)
        raise HTTPException(status_code=502, detail="Could not check with Google Play. Please try again later.")
    pro = await asyncio.to_thread(quota.plan_of, user_id) == "pro"
    return {"ok": True, "state": result["state"], "pro": pro, "expires_at": result["expires_at"]}


@router.post("/v1/billing/play/rtdn", include_in_schema=False)
async def rtdn(request: Request, token: str = "") -> Dict[str, Any]:
    """Real-time developer notifications (Pub/Sub push): renewals, cancellations, refunds. The body is only a hint;
    the truth is always fetched from Google."""
    expected = os.getenv("AKZSA_PLAY_RTDN_TOKEN", "").strip()
    if len(expected) < 24:
        raise HTTPException(status_code=404, detail="Not found.")
    if not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Bad token.")
    try:
        event = json.loads(base64.b64decode((await request.json())["message"]["data"]))
        voided = event.get("voidedPurchaseNotification") or {}
        purchase = (event.get("subscriptionNotification") or voided).get("purchaseToken") or ""
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(status_code=400, detail="Bad payload.")
    if not purchase or event.get("packageName") != package_name():
        return {"ok": True, "ignored": True}
    try:
        await refresh(purchase, None, revoked=bool(voided))
    except PlayError as error:
        if error.status not in (400, 404, 410):
            raise HTTPException(status_code=503, detail="Try again.")       # Pub/Sub redelivers
    except HTTPException:
        pass                                                                # another product
    return {"ok": True}
