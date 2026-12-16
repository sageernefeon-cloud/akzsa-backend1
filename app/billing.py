"""Razorpay billing for AKZSA Pro, plus the usage and admin routes.

How a payment works (nothing is trusted from the phone)
  1. The signed-in app calls POST /v1/billing/checkout {"plan": "monthly"|"yearly"}.
  2. The server asks Razorpay for a Payment Link with the price taken from SERVER settings, remembers the link in
     the database (user, plan, amount) and returns the link's address. The app opens it in the browser.
  3. The person pays on Razorpay's page (UPI, cards, netbanking, wallets). No card data ever touches this server.
  4. Razorpay calls POST /v1/billing/webhook. The server (a) checks the HMAC signature with the webhook secret,
     (b) finds the payment link it created itself, (c) checks status, currency and the exact amount, (d) asks Razorpay
     directly whether the payment really is captured, and only then (e) adds the Pro days, once (idempotent).
  5. The app asks GET /v1/usage and sees plan = "pro".

Pro time stacks: paying again before it ends adds the new days after the old ones.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
import uuid
from typing import Any, Dict, Literal, Optional, Tuple
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from app import accounts, auth_routes, limits, quota, settings
from app import db as dbmod

logger = logging.getLogger("akzsa.billing")

RAZORPAY_API = "https://api.razorpay.com"
PLAN_DAYS = {"monthly": 30, "yearly": 365}
PLAN_LABEL = {"monthly": "AKZSA Pro - 1 month", "yearly": "AKZSA Pro - 1 year"}
_PRICE_DEFAULT = {"monthly": 19_900, "yearly": 149_900}     # paise: Rs 199 and Rs 1,499

CHECKOUT_LIMITER = limits.IpAndInstallLimiter(per_install=5, per_ip=30, window_s=600.0)

router = APIRouter()


# ---------------------------------------------------------------- settings (server side only)

def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def price_paise(plan: str) -> int:
    return max(100, settings.get_int(f"AKZSA_PRICE_{plan.upper()}_PAISE", _PRICE_DEFAULT[plan]))


def public_url() -> str:
    return (_env("AKZSA_PUBLIC_URL", "https://api.nefeon.site")).rstrip("/")


def razorpay_configured() -> bool:
    return bool(_env("RAZORPAY_KEY_ID") and _env("RAZORPAY_KEY_SECRET"))


def razorpay_checkout_enabled() -> bool:
    """Set AKZSA_RAZORPAY_CHECKOUT=false once the Play Store app sells Pro through Google Play. Razorpay still works for
    the website and for old app versions until then."""
    return _env("AKZSA_RAZORPAY_CHECKOUT", "true").lower() not in {"0", "false", "no", "off"}


def prices() -> Dict[str, Any]:
    return {
        plan: {"amount_paise": price_paise(plan), "days": PLAN_DAYS[plan], "label": PLAN_LABEL[plan]}
        for plan in PLAN_DAYS
    }


# ---------------------------------------------------------------- Razorpay API (tests replace these two)

class ProviderError(Exception):
    pass


async def _rzp_post(path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=8.0), auth=(_env("RAZORPAY_KEY_ID"), _env("RAZORPAY_KEY_SECRET"))) as client:
            response = await client.post(RAZORPAY_API + path, json=payload)
    except (httpx.TimeoutException, httpx.RequestError):
        raise ProviderError("network")
    if response.status_code >= 400:
        logger.warning("Razorpay POST %s failed with status %s", path.split("/")[2] if path.count("/") > 1 else path, response.status_code)
        raise ProviderError(f"status {response.status_code}")
    try:
        return response.json()
    except ValueError:
        raise ProviderError("bad json")


async def _rzp_get(path: str) -> Dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=8.0), auth=(_env("RAZORPAY_KEY_ID"), _env("RAZORPAY_KEY_SECRET"))) as client:
            response = await client.get(RAZORPAY_API + path)
    except (httpx.TimeoutException, httpx.RequestError):
        raise ProviderError("network")
    if response.status_code >= 400:
        raise ProviderError(f"status {response.status_code}")
    try:
        return response.json()
    except ValueError:
        raise ProviderError("bad json")


# ---------------------------------------------------------------- routes: usage and prices

@router.get("/v1/usage")
def get_usage(user_id: str = Depends(auth_routes.current_user_id)) -> Dict[str, Any]:
    """What this account has used today and what it is allowed. The app shows it; the server enforces it."""
    data = quota.snapshot(user_id)
    data["prices"] = prices()
    data["payments_available"] = razorpay_configured() and razorpay_checkout_enabled()
    from app import play_billing

    data["play"] = play_billing.public_config()
    return data


@router.get("/v1/billing/plans")
def get_plans() -> Dict[str, Any]:
    free, pro = quota.limits_for("free"), quota.limits_for("pro")
    from app import play_billing

    return {"prices": prices(), "free": free, "pro": pro, "payments_available": razorpay_configured() and razorpay_checkout_enabled(),
            "play": play_billing.public_config()}


# ---------------------------------------------------------------- routes: checkout

class CheckoutIn(BaseModel):
    plan: Literal["monthly", "yearly"]
    offer_id: Optional[str] = Field(default=None, max_length=64)      # an offer card the person tapped; the server re-checks it


def _record_payment(user_id: str, plan: str, amount: int, ref: str, link_id: str, offer_id: Optional[str] = None) -> None:
    with quota.database().tx() as conn:
        conn.execute(
            "INSERT INTO akzsa_payments (id, user_id, plan, amount_paise, link_id, status, created_at, offer_id) VALUES (:i, :u, :p, :a, :l, 'created', :t, :o)",
            {"i": ref, "u": user_id, "p": plan, "a": amount, "l": link_id, "t": int(time.time()), "o": offer_id},
        )


def _price_for_checkout(user_id: str, plan: str, offer_id: Optional[str]) -> Tuple[int, Optional[str]]:
    """The amount to charge, always decided here. A valid offer lowers it; an invalid one is refused, never ignored,
    so a person never pays full price while believing they got the offer."""
    if not offer_id:
        return price_paise(plan), None
    from app import offers

    user_plan = quota.plan_of(user_id)
    try:
        with offers.database().tx() as conn:
            offer = offers.usable_offer(conn, offer_id, user_id, plan, user_plan)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))
    if offer["price_paise"] is None:
        raise HTTPException(status_code=409, detail="This offer is only available through Google Play in the app.")
    return max(100, int(offer["price_paise"])), offer["id"]


@router.post("/v1/billing/checkout")
async def checkout(body: CheckoutIn, request: Request, user_id: str = Depends(auth_routes.current_user_id)) -> Dict[str, Any]:
    if not razorpay_configured():
        raise HTTPException(status_code=503, detail="Payments are not available yet.")
    if not razorpay_checkout_enabled():
        raise HTTPException(status_code=410, detail="Please subscribe from the Google Play Store app.")
    ip = request.client.host if request.client else "unknown"
    allowed, wait = CHECKOUT_LIMITER.check(user_id, ip)
    if not allowed:
        raise HTTPException(status_code=429, detail="Too many payment attempts. Please wait a few minutes.", headers={"Retry-After": str(wait)})
    plan = body.plan
    amount, offer_id = await asyncio.to_thread(_price_for_checkout, user_id, plan, body.offer_id)   # the price always comes from the server
    user = await asyncio.to_thread(accounts.get_user, dbmod.get_database(), user_id)
    ref = uuid.uuid4().hex
    customer: Dict[str, str] = {}
    if user.get("name"):
        customer["name"] = str(user["name"])[:80]
    if user.get("email"):
        customer["email"] = str(user["email"])
    if user.get("phone"):
        customer["contact"] = str(user["phone"])
    payload: Dict[str, Any] = {
        "amount": amount,
        "currency": "INR",
        "accept_partial": False,
        "description": PLAN_LABEL[plan],
        "reference_id": ref,
        "notify": {"sms": False, "email": False},
        "reminder_enable": False,
        "notes": {"plan": plan, "app": "akzsa", **({"offer": offer_id} if offer_id else {})},
        "callback_url": public_url() + "/v1/billing/return",
        "callback_method": "get",
        "expire_by": int(time.time()) + 30 * 60,
    }
    if customer:
        payload["customer"] = customer
    try:
        link = await _rzp_post("/v1/payment_links", payload)
    except ProviderError:
        raise HTTPException(status_code=502, detail="The payment provider could not be reached. Please try again.")
    link_id, url = str(link.get("id") or ""), str(link.get("short_url") or "")
    host = (urlparse(url).hostname or "").lower()
    if not link_id or urlparse(url).scheme != "https" or not (host == "rzp.io" or host.endswith(".rzp.io") or host == "razorpay.com" or host.endswith(".razorpay.com")):
        logger.warning("Razorpay returned an unexpected payment link")
        raise HTTPException(status_code=502, detail="The payment provider returned an unexpected answer.")
    await asyncio.to_thread(_record_payment, user_id, plan, amount, ref, link_id, offer_id)
    return {"url": url, "ref": ref, "plan": plan, "amount_paise": amount, "offer_id": offer_id}


_RETURN_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>AKZSA</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#202329;color:#F2F4F7;font:16px/1.5 system-ui,sans-serif}
main{max-width:22rem;padding:2rem;text-align:center}h1{font-size:1.3rem;color:#48B9C8}p{color:#A8B0BC}</style></head>
<body><main><h1>Thank you!</h1><p>Your payment is being confirmed. Go back to the AKZSA app: your Pro plan switches on within a few seconds.</p></main></body></html>"""


@router.get("/v1/billing/return", include_in_schema=False)
def payment_return() -> HTMLResponse:
    """Where Razorpay sends the browser afterwards. It shows a message only: Pro is switched on by the signed webhook,
    never by this page (anyone could open this address by hand)."""
    return HTMLResponse(_RETURN_PAGE, headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'", "X-Frame-Options": "DENY"})


# ---------------------------------------------------------------- routes: webhook

def verify_signature(raw_body: bytes, signature: str, secret: str) -> bool:
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode("ascii"), signature.strip().lower().encode("ascii", "ignore"))


def activate_payment(link_id: str, reference_id: str, payment_id: str, amount: int, currency: str) -> str:
    """Returns 'activated', 'duplicate', 'unknown' or 'mismatch'. Runs in one transaction, so a repeated or parallel
    webhook can never add the days twice."""
    return _activate(link_id, reference_id, payment_id, amount, currency)[0]


def _activate(link_id: str, reference_id: str, payment_id: str, amount: int, currency: str) -> Tuple[str, str, int]:
    """Same as activate_payment, plus (user_id, new expiry) so the caller can tell the person."""
    now = int(time.time())
    try:
        with quota.database().tx() as conn:
            row = conn.one("SELECT * FROM akzsa_payments WHERE link_id = :l", {"l": link_id})
            if row is None or (reference_id and row["id"] != reference_id):
                return "unknown", "", 0
            if row["status"] == "paid":
                return "duplicate", "", 0
            if currency != "INR" or int(amount) != int(row["amount_paise"]):
                return "mismatch", "", 0
            changed = conn.execute(
                "UPDATE akzsa_payments SET status = 'paid', rzp_payment_id = :p, paid_at = :t WHERE id = :i AND status <> 'paid'",
                {"p": payment_id, "t": now, "i": row["id"]},
            )
            if changed != 1:
                return "duplicate", "", 0
            current = conn.one("SELECT expires_at FROM akzsa_subscriptions WHERE user_id = :u", {"u": row["user_id"]})
            base = max(now, int(current["expires_at"])) if current else now
            days = PLAN_DAYS.get(row["plan"], 30)
            expires = base + days * quota.SECONDS_PER_DAY
            conn.execute(
                "INSERT INTO akzsa_subscriptions (user_id, plan, expires_at, updated_at) VALUES (:u, 'pro', :e, :t) "
                "ON CONFLICT (user_id) DO UPDATE SET plan = 'pro', expires_at = excluded.expires_at, updated_at = excluded.updated_at",
                {"u": row["user_id"], "e": expires, "t": now},
            )
            conn.execute("UPDATE akzsa_payments SET days_added = :d WHERE id = :i", {"d": days, "i": row["id"]})
        return "activated", row["user_id"], expires
    except Exception as error:
        if dbmod.is_integrity_error(error):
            return "duplicate", "", 0
        raise


def _handle_status_event(name: str, payload: Dict[str, Any]) -> str:
    """Link expired or cancelled (nobody paid) and refunds. All of it is idempotent: Razorpay may send an event twice."""
    from app import notifications

    now = int(time.time())
    if name in {"payment_link.expired", "payment_link.cancelled"}:
        link = (payload.get("payment_link") or {}).get("entity") or {}
        link_id = str(link.get("id") or "")
        if not link_id:
            return "ignored"
        status = "expired" if name.endswith("expired") else "cancelled"
        with quota.database().tx() as conn:
            changed = conn.execute("UPDATE akzsa_payments SET status = :s WHERE link_id = :l AND status = 'created'", {"s": status, "l": link_id})
        return status if changed else "ignored"
    # refund.processed
    refund = (payload.get("refund") or {}).get("entity") or {}
    payment_id = str(refund.get("payment_id") or "")
    try:
        refunded = int(refund.get("amount") or 0)
    except (TypeError, ValueError):
        return "ignored"
    if not payment_id or refunded <= 0:
        return "ignored"
    user_id = ""
    with quota.database().tx() as conn:
        row = conn.one("SELECT * FROM akzsa_payments WHERE rzp_payment_id = :p", {"p": payment_id})
        if row is None or row["status"] != "paid":
            return "ignored"
        if refunded < int(row["amount_paise"]):
            logger.warning("partial refund received; Pro time left unchanged (adjust by hand if needed)")
            conn.execute("UPDATE akzsa_payments SET refund_paise = :r WHERE id = :i", {"r": refunded, "i": row["id"]})
            return "partial refund noted"
        conn.execute("UPDATE akzsa_payments SET status = 'refunded', refunded_at = :t, refund_paise = :r WHERE id = :i AND status = 'paid'",
                     {"t": now, "r": refunded, "i": row["id"]})
        user_id = row["user_id"]
        if _env("AKZSA_REFUND_REVOKES_PRO", "true").lower() not in {"0", "false", "no", "off"}:
            days = int(row["days_added"] or PLAN_DAYS.get(row["plan"], 30))
            sub = conn.one("SELECT expires_at FROM akzsa_subscriptions WHERE user_id = :u", {"u": user_id})
            if sub is not None:
                new_expiry = int(sub["expires_at"]) - days * quota.SECONDS_PER_DAY
                if new_expiry <= now:
                    conn.execute("DELETE FROM akzsa_subscriptions WHERE user_id = :u", {"u": user_id})
                else:
                    conn.execute("UPDATE akzsa_subscriptions SET expires_at = :e, updated_at = :t WHERE user_id = :u", {"e": new_expiry, "t": now, "u": user_id})
    notifications.payment_refunded(user_id, payment_id)
    return "refunded"


@router.post("/v1/billing/webhook", include_in_schema=False)
async def webhook(request: Request, x_razorpay_signature: Optional[str] = Header(default=None)) -> JSONResponse:
    secret = _env("RAZORPAY_WEBHOOK_SECRET")
    raw = await request.body()
    if not verify_signature(raw, x_razorpay_signature or "", secret):
        logger.warning("billing webhook rejected: bad signature")
        raise HTTPException(status_code=400, detail="Bad signature.")
    try:
        event = json.loads(raw.decode("utf-8"))
        name = str(event.get("event") or "")
        payload = event.get("payload") or {}
    except (ValueError, UnicodeDecodeError, AttributeError):
        raise HTTPException(status_code=400, detail="Bad payload.")
    if name in {"payment_link.expired", "payment_link.cancelled", "refund.processed"}:
        handled = await asyncio.to_thread(_handle_status_event, name, payload)
        return JSONResponse({"ok": True, "result": handled})
    if name != "payment_link.paid":
        return JSONResponse({"ok": True, "ignored": name[:40]})
    try:
        link = (payload.get("payment_link") or {}).get("entity") or {}
        payment = (payload.get("payment") or {}).get("entity") or {}
        link_id, payment_id = str(link.get("id") or ""), str(payment.get("id") or "")
        reference_id = str(link.get("reference_id") or "")
        amount, currency = int(payment.get("amount") or 0), str(payment.get("currency") or "")
    except (TypeError, ValueError, AttributeError):
        raise HTTPException(status_code=400, detail="Bad payload.")
    if not link_id or not payment_id or str(link.get("status") or "") != "paid" or str(payment.get("status") or "") != "captured":
        return JSONResponse({"ok": True, "ignored": "not captured"})
    # Defence in depth: ask Razorpay directly, so a leaked webhook secret alone cannot give anybody Pro.
    if _env("AKZSA_RAZORPAY_CONFIRM", "true").lower() not in {"0", "false", "no", "off"} and razorpay_configured():
        try:
            confirmed = await _rzp_get(f"/v1/payments/{payment_id}")
        except ProviderError:
            raise HTTPException(status_code=503, detail="Could not confirm the payment yet.", headers={"Retry-After": "30"})   # Razorpay retries
        if str(confirmed.get("status")) != "captured" or int(confirmed.get("amount") or 0) != amount or str(confirmed.get("currency")) != currency:
            logger.warning("billing webhook: Razorpay does not confirm this payment")
            return JSONResponse({"ok": True, "ignored": "not confirmed"})
    result, paid_user, new_expiry = await asyncio.to_thread(_activate, link_id, reference_id, payment_id, amount, currency)
    if result == "activated":
        logger.info("Pro activated by payment")
        from app import notifications

        await asyncio.to_thread(notifications.payment_success, paid_user, payment_id, new_expiry)
    elif result in {"mismatch", "unknown"}:
        logger.warning("billing webhook: payment did not match a checkout (%s)", result)
    return JSONResponse({"ok": True, "result": result})


# ---------------------------------------------------------------- routes: admin (grant Pro to testers)

class AdminPlanIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    plan: Literal["pro", "free"] = "pro"
    days: int = Field(default=30, ge=1, le=3650)


@router.post("/v1/admin/plan", include_in_schema=False)
def admin_plan(body: AdminPlanIn, x_admin_key: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    """Give (or take away) Pro by e-mail. Off (404) unless AKZSA_ADMIN_KEY is set to a long random value."""
    expected = _env("AKZSA_ADMIN_KEY")
    if len(expected) < 24:
        raise HTTPException(status_code=404, detail="Not found.")
    if not hmac.compare_digest((x_admin_key or "").encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Invalid admin key.")
    with dbmod.get_database().tx() as conn:
        row = conn.one("SELECT id FROM users WHERE email = :e", {"e": body.email.strip().lower()})
    if row is None:
        raise HTTPException(status_code=404, detail="No account with that e-mail.")
    if body.plan == "pro":
        expires = quota.grant_pro(row["id"], body.days)
        return {"ok": True, "plan": "pro", "expires_at": expires}
    quota.revoke_pro(row["id"])
    return {"ok": True, "plan": "free"}


# ---------------------------------------------------------------- wiring

def install(app) -> None:
    app.add_exception_handler(quota.QuotaExceeded, quota.handle_exceeded)
    app.include_router(router)
    from app import play_billing

    play_billing.install(app)
    quota.install_refund(app)
