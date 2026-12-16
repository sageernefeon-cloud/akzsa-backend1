"""Google Play Billing for AKZSA Pro (server side).

How a Play purchase works (nothing is trusted from the phone)
  1. The app starts the purchase with Google Play Billing and passes the person's AKZSA user id as the
     "obfuscated account id". Google takes the money and pays it to the developer account later.
  2. The app sends {"product_id", "purchase_token"} to POST /v1/billing/play/verify.
  3. The server asks the Google Play Developer API (purchases.subscriptionsv2.get) what that token really is:
     product, state, expiry time, order id, the account id that was attached to it.
  4. If the product is ours and the purchase belongs to this person, the server stores it and sets the person's Pro
     expiry from Google's expiry time. It also acknowledges the purchase (Google refunds unacknowledged ones after 3 days).
  5. Google then tells the server about every change (renewal, cancel, grace period, hold, expiry, refund) through
     Real-time developer notifications (Pub/Sub push) at POST /v1/billing/play/rtdn. The server re-reads the purchase from
     Google each time, so the notification itself is never trusted either.

Google's expiry time is the truth for Play subscriptions. Pro time that came from Razorpay or from the admin is kept:
the person's Pro lasts until the later of "Google's expiry" and "any other Pro time they have".
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import calendar
import hmac
import json
import logging
import os
import re
import threading
import time
from typing import Any, Dict, Optional
from urllib.parse import quote

import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app import auth_routes, limits, quota
from app import db as dbmod

logger = logging.getLogger("akzsa.play")

API = "https://androidpublisher.googleapis.com/androidpublisher/v3"
_SCOPE = "https://www.googleapis.com/auth/androidpublisher"
_TOKEN_URL = "https://oauth2.googleapis.com/token"

# The person has Pro in these states. During a grace period Google keeps pushing expiryTime forward on its own.
ENTITLED_STATES = {
    "SUBSCRIPTION_STATE_ACTIVE",
    "SUBSCRIPTION_STATE_CANCELED",          # cancelled by the person, but paid time is left
    "SUBSCRIPTION_STATE_IN_GRACE_PERIOD",
}

VERIFY_LIMITER = limits.IpAndInstallLimiter(per_install=20, per_ip=120, window_s=600.0)

router = APIRouter()


# ---------------------------------------------------------------- settings (server side only)

def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _flag(name: str, default: bool) -> bool:
    return _env(name, "true" if default else "false").lower() not in {"0", "false", "no", "off"}


def package_name() -> str:
    return _env("AKZSA_PLAY_PACKAGE", "com.nefeon.akzsa")


def product_id() -> str:
    """The one subscription product in Play Console. Monthly and yearly are two base plans of it."""
    return _env("AKZSA_PLAY_PRODUCT_ID", "akzsa_pro")


def base_plans() -> Dict[str, str]:
    return {
        "monthly": _env("AKZSA_PLAY_BASE_PLAN_MONTHLY", "monthly"),
        "yearly": _env("AKZSA_PLAY_BASE_PLAN_YEARLY", "yearly"),
    }


def plan_for_base_plan(base_plan_id: str) -> str:
    for plan, base in base_plans().items():
        if base and base == base_plan_id:
            return plan
    return "monthly"


def configured() -> bool:
    return get_client().configured


def public_config() -> Dict[str, Any]:
    """What the app needs to know to start a purchase. No secrets."""
    return {"available": configured(), "package": package_name(), "product_id": product_id(), "base_plans": base_plans()}


# ---------------------------------------------------------------- Google API (tests replace the client)

class PlayError(Exception):
    def __init__(self, message: str, status: Optional[int] = None, transient: bool = True):
        super().__init__(message)
        self.status = status
        self.transient = transient          # True: try again later (network, 5xx, 429, our own credentials)


class OwnershipError(Exception):
    """The purchase belongs to another AKZSA account."""


class WrongProduct(Exception):
    """The purchase is not AKZSA Pro."""


def _load_service_account(raw: str) -> Optional[Dict[str, Any]]:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        info = json.loads(raw if raw.startswith("{") else base64.b64decode(raw).decode("utf-8"))
    except (ValueError, binascii.Error):
        logger.error("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON is not valid JSON or base64 JSON; Play billing is off")
        return None
    if not all(info.get(k) for k in ("client_email", "private_key")):
        logger.error("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON is missing client_email or private_key; Play billing is off")
        return None
    return info


class PlayClient:
    def __init__(self, service_account: Optional[Dict[str, Any]]):
        self._sa = service_account
        self._token = ""
        self._token_expires = 0.0
        self._lock = threading.Lock()

    @property
    def configured(self) -> bool:
        return self._sa is not None

    def _access_token(self, force: bool = False) -> str:
        with self._lock:
            now = time.time()
            if not force and self._token and now < self._token_expires - 60:
                return self._token
            assertion = jwt.encode(
                {"iss": self._sa["client_email"], "scope": _SCOPE, "aud": _TOKEN_URL, "iat": int(now), "exp": int(now) + 3600},
                self._sa["private_key"],
                algorithm="RS256",
            )
            response = httpx.post(
                _TOKEN_URL,
                data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
                timeout=10,
            )
            response.raise_for_status()
            body = response.json()
            self._token = body["access_token"]
            self._token_expires = now + int(body.get("expires_in", 3600))
            return self._token

    def _request(self, method: str, path: str) -> Dict[str, Any]:
        if not self.configured:
            raise PlayError("Play billing is not configured", None, transient=True)
        for attempt in (0, 1):
            try:
                response = httpx.request(
                    method, API + path, headers={"Authorization": f"Bearer {self._access_token(force=attempt == 1)}"},
                    json={} if method == "POST" else None, timeout=15,
                )
            except (httpx.HTTPError, KeyError, ValueError) as error:
                logger.warning("Google Play request failed: %s", type(error).__name__)
                raise PlayError("network", None, transient=True)
            if response.status_code == 401 and attempt == 0:
                continue                                 # the cached access token expired; fetch a new one once
            break
        if response.status_code < 300:
            try:
                return response.json() if response.content else {}
            except ValueError:
                raise PlayError("bad json", response.status_code, transient=True)
        if response.status_code in (400, 404, 410):
            raise PlayError("unknown purchase", response.status_code, transient=False)
        if response.status_code in (401, 403):
            logger.error("Google Play refused our service account (HTTP %s). Give it access in Play Console > Users and permissions.", response.status_code)
        else:
            logger.warning("Google Play answered HTTP %s", response.status_code)
        raise PlayError(f"status {response.status_code}", response.status_code, transient=True)

    def get_subscription(self, token: str) -> Dict[str, Any]:
        return self._request("GET", f"/applications/{package_name()}/purchases/subscriptionsv2/tokens/{quote(token, safe='')}")

    def acknowledge(self, product: str, token: str) -> bool:
        self._request("POST", f"/applications/{package_name()}/purchases/subscriptions/{quote(product, safe='')}/tokens/{quote(token, safe='')}:acknowledge")
        return True


_client: Optional[PlayClient] = None
_client_raw: Optional[str] = None


def _raw_credentials() -> str:
    raw = _env("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON")
    path = _env("GOOGLE_PLAY_SERVICE_ACCOUNT_FILE")
    if not raw and path:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = handle.read()
        except OSError:
            logger.error("GOOGLE_PLAY_SERVICE_ACCOUNT_FILE cannot be read; Play billing is off")
    return raw


def get_client() -> PlayClient:
    global _client, _client_raw
    if _client is not None and _client_raw is None:
        return _client                                    # a test client was set by hand
    raw = _raw_credentials()
    if _client is None or _client_raw != raw:
        _client, _client_raw = PlayClient(_load_service_account(raw)), raw
    return _client


def set_client(client: Optional[Any]) -> None:
    """For tests: use a fake client (None goes back to the real one)."""
    global _client, _client_raw
    _client, _client_raw = client, None


# ---------------------------------------------------------------- schema

_DDL = [
    """CREATE TABLE IF NOT EXISTS akzsa_play_subs (
        token TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        product_id TEXT NOT NULL DEFAULT '',
        base_plan_id TEXT NOT NULL DEFAULT '',
        offer_id TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL DEFAULT '',
        expires_at {INT} NOT NULL DEFAULT 0,
        order_id TEXT NOT NULL DEFAULT '',
        auto_renew INTEGER NOT NULL DEFAULT 0,
        test INTEGER NOT NULL DEFAULT 0,
        acknowledged INTEGER NOT NULL DEFAULT 0,
        created_at {INT} NOT NULL,
        updated_at {INT} NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS akzsa_play_subs_user_idx ON akzsa_play_subs (user_id)",
]
_schema_lock = threading.Lock()
_schema_for: Optional[object] = None


def database() -> dbmod.Database:
    global _schema_for
    db = quota.database()          # also creates the plan and payment tables (and their Play columns)
    if _schema_for is not db:
        with _schema_lock:
            if _schema_for is not db:
                int_type = "BIGINT" if db.pg else "INTEGER"
                with db.tx() as conn:
                    for statement in _DDL:
                        conn.execute(statement.replace("{INT}", int_type))
                _schema_for = db
    return db


def reset_schema_cache() -> None:
    """For tests."""
    global _schema_for
    _schema_for = None


# ---------------------------------------------------------------- reading Google's answer

_TIME = re.compile(r"^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.\d+)?Z$")


def _ts(value: Any) -> int:
    match = _TIME.match(str(value or ""))
    if not match:
        return 0
    year, month, day, hour, minute, second = (int(part) for part in match.groups())
    return calendar.timegm((year, month, day, hour, minute, second))


def _price_paise(price: Dict[str, Any]) -> int:
    """Rupees in paise when the plan is priced in INR, else 0 (the revenue list only counts rupees)."""
    if str(price.get("currencyCode") or "") != "INR":
        return 0
    try:
        return max(0, int(price.get("units") or 0) * 100 + int(price.get("nanos") or 0) // 10_000_000)
    except (TypeError, ValueError):
        return 0


def parse_subscription(data: Dict[str, Any]) -> Dict[str, Any]:
    """The few fields we use from a SubscriptionPurchaseV2."""
    items = [item for item in (data.get("lineItems") or []) if isinstance(item, dict)]
    item = next((i for i in items if i.get("productId") == product_id()), items[0] if items else {})
    offer = item.get("offerDetails") or {}
    plan = item.get("autoRenewingPlan") or {}
    return {
        "product_id": str(item.get("productId") or ""),
        "base_plan_id": str(offer.get("basePlanId") or ""),
        "offer_id": str(offer.get("offerId") or ""),
        "state": str(data.get("subscriptionState") or ""),
        "expires_at": _ts(item.get("expiryTime")),
        "order_id": str(item.get("latestSuccessfulOrderId") or data.get("latestOrderId") or ""),
        "auto_renew": bool(plan.get("autoRenewEnabled")),
        "acknowledged": str(data.get("acknowledgementState") or "") == "ACKNOWLEDGEMENT_STATE_ACKNOWLEDGED",
        "account": str((data.get("externalAccountIdentifiers") or {}).get("obfuscatedExternalAccountId") or ""),
        "test": "testPurchase" in data,
        "linked": str(data.get("linkedPurchaseToken") or ""),
        "price_paise": _price_paise(plan.get("recurringPrice") or {}),
    }


# ---------------------------------------------------------------- applying it to the person's plan

def _entitled_until(row: Dict[str, Any]) -> int:
    return int(row["expires_at"]) if row["state"] in ENTITLED_STATES else 0


def _apply_user(conn: Any, user_id: str, now: int) -> int:
    """Sets the person's Pro expiry from all their Play purchases. Returns the new expiry (0 = no Pro).

    Pro time that is NOT from Play (Razorpay, admin gifts) is whatever lies beyond the Play time we applied last time;
    it is kept. So a refund of the Play purchase takes back only the Play time."""
    if conn.one("SELECT 1 AS x FROM users WHERE id = :u", {"u": user_id}) is None:
        return 0                                          # the account was deleted; never give Pro to a ghost
    rows = conn.all("SELECT * FROM akzsa_play_subs WHERE user_id = :u", {"u": user_id})
    play_end = max([_entitled_until(row) for row in rows] or [0])
    sub = conn.one("SELECT expires_at, play_expires_at FROM akzsa_subscriptions WHERE user_id = :u", {"u": user_id})
    old_play = int(sub["play_expires_at"] or 0) if sub else 0
    current = int(sub["expires_at"]) if sub else 0
    other = current if current > old_play else 0
    new = max(other, play_end)
    if new <= 0:
        if sub is not None:
            conn.execute("DELETE FROM akzsa_subscriptions WHERE user_id = :u", {"u": user_id})
        return 0
    conn.execute(
        "INSERT INTO akzsa_subscriptions (user_id, plan, expires_at, updated_at, play_expires_at) VALUES (:u, 'pro', :e, :t, :p) "
        "ON CONFLICT (user_id) DO UPDATE SET plan = 'pro', expires_at = excluded.expires_at, updated_at = excluded.updated_at, "
        "play_expires_at = excluded.play_expires_at",
        {"u": user_id, "e": new, "t": now, "p": play_end},
    )
    return new


def _offer_row_for(play_offer_id: str) -> Optional[str]:
    """Which admin offer card (if any) this Google offer belongs to, so its use is counted."""
    if not play_offer_id:
        return None
    from app import offers

    with offers.database().tx() as conn:
        row = conn.one("SELECT id FROM akzsa_offers WHERE play_offer_id = :o ORDER BY created_at DESC LIMIT 1", {"o": play_offer_id})
    return row["id"] if row else None


def _record_order(conn: Any, user_id: str, parsed: Dict[str, Any], token: str, now: int, offer_row_id: Optional[str]) -> Optional[str]:
    """One payment row per Google order (the first purchase and every renewal). Returns the payment id if it is new."""
    order = parsed["order_id"]
    if not order or parsed["state"] not in ENTITLED_STATES:
        return None
    payment_id = "gp_" + order
    if conn.one("SELECT 1 AS x FROM akzsa_payments WHERE id = :i", {"i": payment_id}):
        return None
    conn.execute(
        "INSERT INTO akzsa_payments (id, user_id, plan, amount_paise, status, created_at, paid_at, offer_id, provider, purchase_token, order_id) "
        "VALUES (:i, :u, :p, :a, 'paid', :t, :t, :o, 'google_play', :k, :r)",
        {"i": payment_id, "u": user_id, "p": plan_for_base_plan(parsed["base_plan_id"]),
         "a": 0 if parsed["test"] else parsed["price_paise"], "t": now, "o": offer_row_id, "k": token, "r": order},
    )
    return payment_id


def _user_exists(conn: Any, user_id: str) -> bool:
    return bool(user_id) and conn.one("SELECT 1 AS x FROM users WHERE id = :u", {"u": user_id}) is not None


def sync_token(token: str, caller_id: str = "") -> Dict[str, Any]:
    """Reads the purchase from Google, stores it and updates the person's Pro time.

    caller_id is the signed-in person when the app calls (verify); empty when Google's notification calls.
    Raises PlayError (Google), WrongProduct, OwnershipError."""
    for attempt in (0, 1):
        try:
            return _sync_token_once(token, caller_id)
        except Exception as error:
            if attempt == 0 and dbmod.is_integrity_error(error):
                continue                                  # verify and a notification raced to insert the same token
            raise
    raise PlayError("could not store the purchase")        # pragma: no cover


def _sync_token_once(token: str, caller_id: str) -> Dict[str, Any]:
    client = get_client()
    data = client.get_subscription(token)
    parsed = parse_subscription(data)
    if parsed["product_id"] != product_id():
        raise WrongProduct()
    now = int(time.time())
    db = database()
    new_payment: Optional[str] = None
    offer_row = _offer_row_for(parsed["offer_id"])       # looked up before the transaction below (one transaction at a time)
    with db.tx() as conn:
        row = conn.one("SELECT * FROM akzsa_play_subs WHERE token = :t", {"t": token})
        account = parsed["account"]
        if row is not None:
            owner = row["user_id"]
        else:
            owner = account if _user_exists(conn, account) else ""
            if not owner and parsed["linked"]:
                linked = conn.one("SELECT user_id FROM akzsa_play_subs WHERE token = :t", {"t": parsed["linked"]})
                owner = linked["user_id"] if linked else ""
            if not owner and caller_id and not account:
                owner = caller_id                          # the app did not attach an account id; trust the signed-in caller
        if caller_id and owner and owner != caller_id:
            raise OwnershipError()
        if caller_id and account and _user_exists(conn, account) and account != caller_id:
            raise OwnershipError()
        if not owner or not _user_exists(conn, owner):
            return {"status": "unknown_user", "user_id": "", "pro": False, "expires_at": 0, "state": parsed["state"]}
        first_time = row is None
        if first_time:
            conn.execute(
                "INSERT INTO akzsa_play_subs (token, user_id, product_id, base_plan_id, offer_id, state, expires_at, order_id, auto_renew, test, "
                "acknowledged, created_at, updated_at) VALUES (:k, :u, :p, :b, :o, :s, :e, :r, :a, :x, :g, :t, :t)",
                {"k": token, "u": owner, "p": parsed["product_id"], "b": parsed["base_plan_id"], "o": parsed["offer_id"], "s": parsed["state"],
                 "e": parsed["expires_at"], "r": parsed["order_id"], "a": 1 if parsed["auto_renew"] else 0, "x": 1 if parsed["test"] else 0,
                 "g": 1 if parsed["acknowledged"] else 0, "t": now},
            )
        else:
            conn.execute(
                "UPDATE akzsa_play_subs SET state = :s, expires_at = :e, order_id = :r, auto_renew = :a, acknowledged = :g, updated_at = :t WHERE token = :k",
                {"s": parsed["state"], "e": parsed["expires_at"], "r": parsed["order_id"], "a": 1 if parsed["auto_renew"] else 0,
                 "g": 1 if parsed["acknowledged"] else 0, "t": now, "k": token},
            )
        if parsed["test"] and not _flag("AKZSA_PLAY_ALLOW_TEST", True):
            conn.execute("UPDATE akzsa_play_subs SET state = 'TEST_NOT_ALLOWED' WHERE token = :k", {"k": token})
            parsed["state"] = "TEST_NOT_ALLOWED"
        new_payment = _record_order(conn, owner, parsed, token, now, offer_row if first_time else None)
        expires = _apply_user(conn, owner, now)
    # After the database work: acknowledge (best effort) and tell the person.
    if parsed["state"] in ENTITLED_STATES and not parsed["acknowledged"]:
        try:
            client.acknowledge(parsed["product_id"], token)
            with db.tx() as conn:
                conn.execute("UPDATE akzsa_play_subs SET acknowledged = 1 WHERE token = :k", {"k": token})
        except PlayError:
            logger.warning("could not acknowledge a Play purchase yet; the app or the next notification will try again")
    if new_payment:
        from app import notifications

        notifications.payment_success(owner, new_payment, expires)
    return {"status": "ok", "user_id": owner, "pro": expires > now, "expires_at": expires, "state": parsed["state"], "auto_renew": parsed["auto_renew"]}


def mark_voided(token: str, order_id: str) -> Dict[str, Any]:
    """Google says an order was refunded or charged back. Mark the payment, then re-read the purchase: Google's state
    (usually expired, because a refund normally takes the access away) decides what the person keeps."""
    from app import notifications

    db = database()
    now = int(time.time())
    user_id, payment_id = "", ""
    with db.tx() as conn:
        row = conn.one("SELECT user_id FROM akzsa_play_subs WHERE token = :t", {"t": token})
        if row is not None:
            user_id = row["user_id"]
        pay = conn.one("SELECT id, user_id, status FROM akzsa_payments WHERE id = :i", {"i": "gp_" + order_id}) if order_id else None
        if pay is not None and pay["status"] == "paid":
            conn.execute("UPDATE akzsa_payments SET status = 'refunded', refunded_at = :t, refund_paise = amount_paise WHERE id = :i AND status = 'paid'",
                         {"t": now, "i": pay["id"]})
            payment_id, user_id = pay["id"], pay["user_id"]
    result: Dict[str, Any] = {"status": "ignored"}
    if user_id:
        try:
            result = sync_token(token)
        except (PlayError, WrongProduct, OwnershipError):
            result = {"status": "marked"}
        if payment_id:
            notifications.payment_refunded(user_id, payment_id)
    return result


# ---------------------------------------------------------------- routes

class VerifyIn(BaseModel):
    product_id: str = Field(min_length=1, max_length=100)
    purchase_token: str = Field(min_length=10, max_length=4096)


@router.post("/v1/billing/play/verify")
async def verify(body: VerifyIn, request: Request, user_id: str = Depends(auth_routes.current_user_id)) -> Dict[str, Any]:
    """The app sends what Google Play Billing gave it; the server asks Google and switches Pro on (or not)."""
    if not configured():
        raise HTTPException(status_code=503, detail="Google Play purchases are not switched on yet.")
    ip = request.client.host if request.client else "unknown"
    allowed, wait = VERIFY_LIMITER.check(user_id, ip)
    if not allowed:
        raise HTTPException(status_code=429, detail="Too many attempts. Please wait a few minutes.", headers={"Retry-After": str(wait)})
    if body.product_id != product_id():
        raise HTTPException(status_code=400, detail="This is not an AKZSA Pro purchase.")
    try:
        result = await asyncio.to_thread(sync_token, body.purchase_token.strip(), user_id)
    except WrongProduct:
        raise HTTPException(status_code=400, detail="This is not an AKZSA Pro purchase.")
    except OwnershipError:
        raise HTTPException(status_code=403, detail="This purchase belongs to a different AKZSA account.")
    except PlayError as error:
        if not error.transient:
            raise HTTPException(status_code=400, detail="Google Play does not know this purchase.")
        raise HTTPException(status_code=502, detail="Could not reach Google Play right now. Please try again in a minute.")
    if result["status"] != "ok":
        raise HTTPException(status_code=409, detail="This purchase could not be matched to your account.")
    return {"ok": True, "pro": result["pro"], "expires_at": result["expires_at"], "state": result["state"], "auto_renew": result.get("auto_renew", False)}


@router.post("/v1/billing/play/rtdn", include_in_schema=False)
async def rtdn(request: Request, token: str = "") -> JSONResponse:
    """Google's real-time developer notifications, delivered by a Pub/Sub push subscription whose endpoint is
    https://<server>/v1/billing/play/rtdn?token=<AKZSA_PLAY_RTDN_SECRET>. The message only says WHICH purchase changed;
    the server re-reads that purchase from Google, so a forged message can change nothing."""
    secret = _env("AKZSA_PLAY_RTDN_SECRET")
    if len(secret) < 24:
        raise HTTPException(status_code=404, detail="Not found.")
    if not hmac.compare_digest(token.encode("utf-8"), secret.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Bad token.")
    try:
        envelope = await request.json()
        raw = base64.b64decode(str((envelope.get("message") or {}).get("data") or ""))
        message = json.loads(raw.decode("utf-8"))
        if not isinstance(message, dict):
            raise ValueError("not an object")
    except (ValueError, UnicodeDecodeError, binascii.Error, AttributeError):
        logger.warning("Play notification dropped: unreadable body")
        return JSONResponse({"ok": True, "ignored": "unreadable"})       # 200 so Pub/Sub does not resend garbage forever
    if message.get("packageName") and message.get("packageName") != package_name():
        return JSONResponse({"ok": True, "ignored": "other app"})
    if "testNotification" in message:
        logger.info("Play test notification received")
        return JSONResponse({"ok": True, "result": "test"})
    try:
        sub = message.get("subscriptionNotification")
        if isinstance(sub, dict) and sub.get("purchaseToken"):
            result = await asyncio.to_thread(sync_token, str(sub["purchaseToken"]), "")
            return JSONResponse({"ok": True, "result": result["status"]})
        voided = message.get("voidedPurchaseNotification")
        if isinstance(voided, dict) and voided.get("purchaseToken") and int(voided.get("productType") or 0) == 1:
            result = await asyncio.to_thread(mark_voided, str(voided["purchaseToken"]), str(voided.get("orderId") or ""))
            return JSONResponse({"ok": True, "result": result.get("status", "ok")})
    except WrongProduct:
        return JSONResponse({"ok": True, "ignored": "other product"})
    except OwnershipError:
        return JSONResponse({"ok": True, "ignored": "owner mismatch"})
    except PlayError as error:
        if not error.transient:
            return JSONResponse({"ok": True, "ignored": "unknown purchase"})
        raise HTTPException(status_code=503, detail="Could not read the purchase yet.", headers={"Retry-After": "60"})      # Pub/Sub retries
    return JSONResponse({"ok": True, "ignored": "not a subscription event"})


def install(app) -> None:
    app.include_router(router)
