"""Operator API for the admin panel: dashboard numbers, users, payments, notifications, offers, prices and limits.

Everything here lives under /v1/admin and needs the operator key (header X-Admin-Key = AKZSA_ADMIN_KEY, at least 24
characters). Without that variable the whole API answers 404, as if it did not exist. The web panel (next stage) puts a
login in front of these same endpoints; the rules below stay the same:

  * wrong keys are counted per IP: 10 wrong in 15 minutes locks that IP out for the rest of the window, even with
    the right key afterwards, so the key cannot be guessed
  * every change is written to an audit log (who, what, which person, when)
  * nothing returns password hashes or tokens
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import time
import uuid
from calendar import timegm
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Request
from pydantic import BaseModel, Field

from app import accounts, auth_routes, billing, limits, notifications, offers, quota, settings
from app import db as dbmod
from app.accounts import AccountError

logger = logging.getLogger("akzsa.admin")

IST = 19_800
router = APIRouter(prefix="/v1/admin", tags=["admin"], include_in_schema=False)

ADMIN_FAILS = limits.SlidingWindowLimiter(10, 900)     # wrong keys per IP
ADMIN_CALLS = limits.SlidingWindowLimiter(300, 60)     # all calls per IP, generous: a panel makes several per page

_DDL = [
    """CREATE TABLE IF NOT EXISTS akzsa_audit (
        id TEXT PRIMARY KEY,
        at {INT} NOT NULL,
        actor TEXT NOT NULL,
        action TEXT NOT NULL,
        target TEXT NOT NULL DEFAULT '',
        detail TEXT NOT NULL DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS akzsa_audit_at_idx ON akzsa_audit (at)",
]
_schema_for: Optional[object] = None


def _db() -> dbmod.Database:
    global _schema_for
    db = dbmod.get_database()
    if _schema_for is not db:
        with db.tx() as conn:
            for statement in _DDL:
                conn.execute(statement.replace("{INT}", "BIGINT" if db.pg else "INTEGER"))
        _schema_for = db
    return db


def reset_limiters() -> None:
    """For tests."""
    global _schema_for
    ADMIN_FAILS.reset()
    ADMIN_CALLS.reset()
    _schema_for = None


def _ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def require_admin(request: Request, x_admin_key: Optional[str] = Header(default=None)) -> str:
    """Returns the actor name for the audit log."""
    expected = os.getenv("AKZSA_ADMIN_KEY", "").strip()
    if len(expected) < 24:
        raise AccountError(404, "Not found.")
    ip = _ip(request)
    blocked, wait = ADMIN_FAILS.peek(ip)
    if blocked:
        raise AccountError(429, "Too many wrong keys. Try again later.", retry_after=wait)
    allowed, wait = ADMIN_CALLS.check(ip)
    if not allowed:
        raise AccountError(429, "Too many requests.", retry_after=wait)
    if not hmac.compare_digest((x_admin_key or "").encode("utf-8"), expected.encode("utf-8")):
        ADMIN_FAILS.check(ip)
        raise AccountError(401, "Invalid admin key.")
    return "operator"


Admin = Depends(require_admin)


def audit(actor: str, action: str, target: str = "", detail: Any = None) -> None:
    try:
        with _db().tx() as conn:
            conn.execute("INSERT INTO akzsa_audit (id, at, actor, action, target, detail) VALUES (:i, :t, :a, :x, :g, :d)",
                         {"i": uuid.uuid4().hex, "t": int(time.time()), "a": actor, "x": action[:60], "g": str(target)[:120],
                          "d": json.dumps(detail, ensure_ascii=False)[:1000] if detail is not None else ""})
    except Exception:
        logger.exception("could not write the audit log")


def _bad(message: str, status: int = 400) -> AccountError:
    return AccountError(status, message)


# ---------------------------------------------------------------- dashboard

def _ist_day_start(now: int) -> int:
    return ((now + IST) // 86_400) * 86_400 - IST


def _ist_month_start(now: int) -> int:
    d = datetime.fromtimestamp(now + IST, timezone.utc)
    return timegm((d.year, d.month, 1, 0, 0, 0)) - IST


@router.get("/keys")
def key_status(admin: str = Admin) -> dict:
    from app import keypool

    return {"keys": keypool.status()}


@router.get("/stats")
def stats(_: str = Admin) -> Dict[str, Any]:
    now = int(time.time())
    today, month = _ist_day_start(now), _ist_month_start(now)
    quota.database()
    notifications.database()
    with dbmod.get_database().tx() as conn:
        def n(sql: str, **p: Any) -> int:
            row = conn.one(sql, p)
            return int(next(iter(row.values())) or 0) if row else 0

        users = n("SELECT COUNT(*) FROM users")
        pro = n("SELECT COUNT(*) FROM akzsa_subscriptions WHERE plan = 'pro' AND expires_at > :n", n=now)
        paid = "status IN ('paid')"
        data = {
            "users": {
                "total": users, "pro": pro, "free": max(0, users - pro),
                "new_today": n("SELECT COUNT(*) FROM users WHERE created_at >= :t", t=today),
                "new_7_days": n("SELECT COUNT(*) FROM users WHERE created_at >= :t", t=now - 7 * 86_400),
                "active_7_days": n("SELECT COUNT(*) FROM users WHERE last_login_at >= :t", t=now - 7 * 86_400),
                "with_push_device": n("SELECT COUNT(DISTINCT user_id) FROM devices"),
                "pro_ending_in_7_days": n("SELECT COUNT(*) FROM akzsa_subscriptions WHERE plan = 'pro' AND expires_at > :n AND expires_at <= :u", n=now, u=now + 7 * 86_400),
            },
            "revenue_paise": {
                "today": n(f"SELECT COALESCE(SUM(amount_paise), 0) FROM akzsa_payments WHERE {paid} AND paid_at >= :t", t=today),
                "this_month": n(f"SELECT COALESCE(SUM(amount_paise), 0) FROM akzsa_payments WHERE {paid} AND paid_at >= :t", t=month),
                "all_time": n(f"SELECT COALESCE(SUM(amount_paise), 0) FROM akzsa_payments WHERE {paid}"),
                "refunded": n("SELECT COALESCE(SUM(refund_paise), 0) FROM akzsa_payments WHERE status = 'refunded'"),
            },
            "payments": {
                "paid": n("SELECT COUNT(*) FROM akzsa_payments WHERE status = 'paid'"),
                "pending": n("SELECT COUNT(*) FROM akzsa_payments WHERE status = 'created' AND created_at > :t", t=now - 1800),
                "expired": n("SELECT COUNT(*) FROM akzsa_payments WHERE status = 'expired'"),
                "refunded": n("SELECT COUNT(*) FROM akzsa_payments WHERE status = 'refunded'"),
            },
            "notifications": {
                "sent": n("SELECT COUNT(*) FROM akzsa_notifications WHERE status = 'sent'"),
                "scheduled": n("SELECT COUNT(*) FROM akzsa_notifications WHERE status = 'scheduled'"),
            },
        }
    data["push_configured"] = push_configured()
    data["payments_configured"] = billing.razorpay_configured()
    return data


def push_configured() -> bool:
    from app import push

    return push.get_client().configured


# ---------------------------------------------------------------- users

def _user_row(row: Dict[str, Any], now: int) -> Dict[str, Any]:
    expires = row.get("expires_at")
    active = expires is not None and int(expires) > now
    return {"id": row["id"], "email": row["email"], "name": row["name"], "phone": row["phone"], "created_at": row["created_at"],
            "last_login_at": row["last_login_at"], "plan": "pro" if active else "free", "pro_expires_at": int(expires) if active else None}


def _like(q: str) -> str:
    return "%" + q.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


@router.get("/users")
def list_users(q: str = "", plan: str = "", limit: int = 25, offset: int = 0, _: str = Admin) -> Dict[str, Any]:
    now = int(time.time())
    quota.database()
    where, params = [], {"n": now, "l": min(100, max(1, limit)), "o": max(0, offset)}
    if q.strip():
        where.append("(LOWER(u.email) LIKE :like ESCAPE '\\' OR LOWER(u.name) LIKE :like ESCAPE '\\' OR u.phone LIKE :like ESCAPE '\\')")
        params["like"] = _like(q)
    if plan == "pro":
        where.append("s.expires_at > :n")
    elif plan == "free":
        where.append("(s.expires_at IS NULL OR s.expires_at <= :n)")
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    base = f"FROM users u LEFT JOIN akzsa_subscriptions s ON s.user_id = u.id{clause}"
    with dbmod.get_database().tx() as conn:
        total = int(conn.one(f"SELECT COUNT(*) AS c {base}", {k: v for k, v in params.items() if k not in {"l", "o"}})["c"])
        rows = conn.all(f"SELECT u.id, u.email, u.name, u.phone, u.created_at, u.last_login_at, s.expires_at {base} ORDER BY u.created_at DESC LIMIT :l OFFSET :o", params)
    return {"total": total, "users": [_user_row(r, now) for r in rows]}


@router.get("/users/{user_id}")
def user_detail(user_id: str, _: str = Admin) -> Dict[str, Any]:
    now = int(time.time())
    quota.database()
    notifications.database()
    with dbmod.get_database().tx() as conn:
        row = conn.one("SELECT u.id, u.email, u.name, u.phone, u.created_at, u.last_login_at, s.expires_at FROM users u "
                       "LEFT JOIN akzsa_subscriptions s ON s.user_id = u.id WHERE u.id = :i", {"i": user_id})
        if row is None:
            raise _bad("No such user.", 404)
        devices = conn.all("SELECT platform, app_version, created_at, last_seen_at FROM devices WHERE user_id = :u ORDER BY updated_at DESC", {"u": user_id})
        payments = conn.all("SELECT id, plan, amount_paise, status, created_at, paid_at, offer_id FROM akzsa_payments WHERE user_id = :u ORDER BY created_at DESC LIMIT 20", {"u": user_id})
        unread = int(conn.one("SELECT COUNT(*) AS c FROM akzsa_inbox WHERE user_id = :u AND read_at IS NULL", {"u": user_id})["c"])
        pref = conn.one("SELECT offers_news FROM akzsa_notif_prefs WHERE user_id = :u", {"u": user_id})
    return {"user": _user_row(row, now), "devices": devices, "payments": payments, "usage": quota.snapshot(user_id), "inbox_unread": unread,
            "offers_news": True if pref is None else bool(pref["offers_news"])}


class PlanIn(BaseModel):
    plan: Literal["pro", "free"]
    days: int = Field(default=30, ge=1, le=3650)
    reason: str = Field(min_length=3, max_length=200)


@router.post("/users/{user_id}/plan")
def set_plan(user_id: str, body: PlanIn, actor: str = Admin) -> Dict[str, Any]:
    if accounts.find_user(dbmod.get_database(), user_id=user_id) is None:
        raise _bad("No such user.", 404)
    event = f"admin:{uuid.uuid4().hex}"
    if body.plan == "pro":
        expires = quota.grant_pro(user_id, body.days)
        audit(actor, "plan.grant", user_id, {"days": body.days, "reason": body.reason})
        notifications.plan_changed(user_id, event, "Pro added to your account", f"We added {body.days} day{'s' if body.days != 1 else ''} of AKZSA Pro to your account.")
        return {"ok": True, "plan": "pro", "expires_at": expires}
    quota.revoke_pro(user_id)
    audit(actor, "plan.revoke", user_id, {"reason": body.reason})
    notifications.plan_changed(user_id, event, "Your Pro plan has ended", "Your AKZSA Pro plan was ended by support. Contact us if this is a mistake.")
    return {"ok": True, "plan": "free"}


@router.delete("/users/{user_id}")
def delete_user(user_id: str, actor: str = Admin) -> Dict[str, Any]:
    user = accounts.find_user(dbmod.get_database(), user_id=user_id)
    if user is None:
        raise _bad("No such user.", 404)
    accounts.delete_account(dbmod.get_database(), user_id)
    audit(actor, "user.delete", user_id, {"email": user["email"]})
    return {"ok": True}


# ---------------------------------------------------------------- payments

@router.get("/payments")
def list_payments(status: str = "", limit: int = 25, offset: int = 0, _: str = Admin) -> Dict[str, Any]:
    quota.database()
    params: Dict[str, Any] = {"l": min(100, max(1, limit)), "o": max(0, offset)}
    clause = ""
    if status:
        if status not in {"created", "paid", "expired", "cancelled", "refunded"}:
            raise _bad("Unknown status.")
        clause, params["s"] = " WHERE p.status = :s", status
    with dbmod.get_database().tx() as conn:
        total = int(conn.one(f"SELECT COUNT(*) AS c FROM akzsa_payments p{clause}", {k: v for k, v in params.items() if k in {"s"}})["c"])
        rows = conn.all("SELECT p.id, p.user_id, u.email, p.plan, p.amount_paise, p.status, p.created_at, p.paid_at, p.refunded_at, p.refund_paise, p.offer_id "
                        f"FROM akzsa_payments p LEFT JOIN users u ON u.id = p.user_id{clause} ORDER BY p.created_at DESC LIMIT :l OFFSET :o", params)
    return {"total": total, "payments": rows}


# ---------------------------------------------------------------- notifications

class NotificationIn(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    body: str = Field(min_length=1, max_length=500)
    kind: Literal["news", "offer", "account"] = "news"
    audience: Literal["all", "free", "pro", "pro_expiring", "user"] = "all"
    audience_value: str = Field(default="", max_length=254)       # email or user id for "user"; number of days for "pro_expiring"
    link: str = Field(default="", max_length=500)
    when: Literal["now", "schedule", "draft"] = "now"
    scheduled_at: Optional[int] = None


def _run_dispatch(notification_id: str) -> None:
    try:
        notifications.dispatch(notification_id)
    except Exception:
        logger.exception("dispatch failed")


@router.post("/notifications")
def create_notification(body: NotificationIn, background: BackgroundTasks, actor: str = Admin) -> Dict[str, Any]:
    if body.when == "schedule" and body.scheduled_at is None:
        raise _bad("Pick a time to schedule it.")
    try:
        if body.audience == "user":
            with notifications.database().tx() as conn:
                if not notifications.resolve_audience(conn, "user", body.audience_value, body.kind):
                    raise ValueError("No user matches that email or id.")
        row = notifications.create(body.title, body.body, body.kind, body.audience, body.audience_value, body.link,
                                   scheduled_at=(body.scheduled_at if body.when == "schedule" else int(time.time()) if body.when == "now" else None),
                                   created_by=actor)
    except notifications.AudienceError as error:
        raise _bad(str(error))
    except ValueError as error:
        raise _bad(str(error))
    audit(actor, "notification.create", row["id"], {"audience": body.audience, "when": body.when, "title": body.title})
    if body.when == "now":
        background.add_task(_run_dispatch, row["id"])      # the response returns at once; the sender runs right after
    return row


class AudienceCountIn(BaseModel):
    audience: Literal["all", "free", "pro", "pro_expiring", "user"]
    audience_value: str = Field(default="", max_length=254)
    kind: Literal["news", "offer", "account"] = "news"


@router.post("/notifications/audience-count")
def audience_count(body: AudienceCountIn, _: str = Admin) -> Dict[str, int]:
    try:
        return {"count": notifications.count_audience(body.audience, body.audience_value, body.kind)}
    except notifications.AudienceError as error:
        raise _bad(str(error))


@router.get("/notifications")
def list_notifications(limit: int = 30, offset: int = 0, _: str = Admin) -> Dict[str, Any]:
    return {"notifications": notifications.history(limit, offset)}


@router.get("/notifications/{notification_id}")
def get_notification(notification_id: str, _: str = Admin) -> Dict[str, Any]:
    row = notifications.get(notification_id)
    if row is None:
        raise _bad("No such notification.", 404)
    return row


@router.post("/notifications/{notification_id}/send")
def send_notification(notification_id: str, background: BackgroundTasks, actor: str = Admin) -> Dict[str, Any]:
    row = notifications.get(notification_id)
    if row is None:
        raise _bad("No such notification.", 404)
    if row["status"] not in {"draft", "scheduled"}:
        raise _bad("This notification was already sent or cancelled.", 409)
    audit(actor, "notification.send", notification_id)
    background.add_task(_run_dispatch, notification_id)
    return {"ok": True}


@router.post("/notifications/{notification_id}/cancel")
def cancel_notification(notification_id: str, actor: str = Admin) -> Dict[str, Any]:
    if not notifications.cancel(notification_id):
        raise _bad("Only a draft or scheduled notification can be cancelled.", 409)
    audit(actor, "notification.cancel", notification_id)
    return {"ok": True}


# ---------------------------------------------------------------- offers

class OfferIn(BaseModel):
    title: Optional[str] = Field(default=None, max_length=80)
    text: Optional[str] = Field(default=None, max_length=300)
    image_url: Optional[str] = Field(default=None, max_length=500)
    badge: Optional[str] = Field(default=None, max_length=24)
    button_label: Optional[str] = Field(default=None, max_length=30)
    action: Optional[Literal["pro_monthly", "pro_yearly", "link", "none"]] = None
    link: Optional[str] = Field(default=None, max_length=500)
    price_paise: Optional[int] = None
    starts_at: Optional[int] = None
    ends_at: Optional[int] = None
    audience: Optional[Literal["all", "free", "pro"]] = None
    priority: Optional[int] = None
    active: Optional[bool] = None
    one_per_user: Optional[bool] = None
    max_uses: Optional[int] = None
    play_offer_id: Optional[str] = Field(default=None, max_length=63)
    play_base_plan_id: Optional[str] = Field(default=None, max_length=63)


def _offer_data(body: OfferIn) -> Dict[str, Any]:
    """Only the fields the admin actually sent (so an edit can leave the others alone)."""
    return body.model_dump(exclude_unset=True)


@router.get("/offers")
def list_offers(_: str = Admin) -> Dict[str, Any]:
    quota.database()
    return {"offers": offers.list_all()}


@router.post("/offers")
def create_offer(body: OfferIn, actor: str = Admin) -> Dict[str, Any]:
    quota.database()
    try:
        row = offers.create(_offer_data(body))
    except ValueError as error:
        raise _bad(str(error))
    audit(actor, "offer.create", row["id"], {"title": row["title"], "price_paise": row["price_paise"]})
    return row


@router.put("/offers/{offer_id}")
def update_offer(offer_id: str, body: OfferIn, actor: str = Admin) -> Dict[str, Any]:
    quota.database()
    try:
        row = offers.update(offer_id, _offer_data(body))
    except ValueError as error:
        raise _bad(str(error))
    if row is None:
        raise _bad("No such offer.", 404)
    audit(actor, "offer.update", offer_id, _offer_data(body))
    return row


@router.delete("/offers/{offer_id}")
def delete_offer(offer_id: str, actor: str = Admin) -> Dict[str, Any]:
    quota.database()
    if not offers.delete(offer_id):
        raise _bad("No such offer.", 404)
    audit(actor, "offer.delete", offer_id)
    return {"ok": True}


# ---------------------------------------------------------------- prices and limits

def _setting_defaults() -> Dict[str, int]:
    out = {f"AKZSA_PRICE_{plan.upper()}_PAISE": amount for plan, amount in billing._PRICE_DEFAULT.items()}
    for plan, values in quota._DEFAULTS.items():
        for key, value in values.items():
            out[f"AKZSA_{plan.upper()}_{key.upper()}"] = value
    return out


@router.get("/settings")
def get_settings(_: str = Admin) -> Dict[str, Any]:
    return {"settings": settings.current(_setting_defaults())}


class SettingIn(BaseModel):
    name: str = Field(max_length=60)
    value: Optional[int] = None          # null removes the override (back to the server's environment value)


@router.put("/settings")
def put_setting(body: SettingIn, actor: str = Admin) -> Dict[str, Any]:
    try:
        settings.set_value(dbmod.get_database(), body.name, body.value)
    except ValueError as error:
        raise _bad(str(error))
    audit(actor, "setting.change", body.name, {"value": body.value})
    return {"settings": settings.current(_setting_defaults())}


# ---------------------------------------------------------------- jobs and audit

@router.post("/jobs/run")
def run_jobs(actor: str = Admin) -> Dict[str, Any]:
    """For a cron job (every 5 minutes): sends due scheduled notifications and the plan-ending reminders."""
    return notifications.run_jobs()


@router.get("/audit")
def audit_log(limit: int = 50, offset: int = 0, _: str = Admin) -> Dict[str, Any]:
    with _db().tx() as conn:
        rows = conn.all("SELECT * FROM akzsa_audit ORDER BY at DESC LIMIT :l OFFSET :o", {"l": min(200, max(1, limit)), "o": max(0, offset)})
    return {"audit": rows}


def install(app) -> None:
    app.include_router(router)
    from app import admin_web
    app.include_router(admin_web.router)
