"""Offer cards, managed from the admin panel and shown in the app.

An offer is a card: title, text, optional image, a badge such as "30% OFF", a button, and optionally a discounted
price for one plan. The app only DISPLAYS what GET /v1/offers returns. When a person taps the button for a priced offer,
the app sends the offer id to /v1/billing/checkout and the SERVER decides the price again from this table, checks the
dates and the audience, and applies the limits below. The app can never choose a price.

Button actions
  pro_monthly / pro_yearly  open the checkout for that plan (at the offer price, if it has one)
  link                      open an https page or an in-app screen (akzsa://pro, akzsa://inbox, ...)
  none                      an information card without a button
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends

from app import auth_routes, quota
from app import db as dbmod

logger = logging.getLogger("akzsa.offers")

ACTIONS = ("pro_monthly", "pro_yearly", "link", "none")
AUDIENCES = ("all", "free", "pro")
PLAN_OF_ACTION = {"pro_monthly": "monthly", "pro_yearly": "yearly"}

_DDL = [
    """CREATE TABLE IF NOT EXISTS akzsa_offers (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        text TEXT NOT NULL DEFAULT '',
        image_url TEXT NOT NULL DEFAULT '',
        badge TEXT NOT NULL DEFAULT '',
        button_label TEXT NOT NULL DEFAULT '',
        action TEXT NOT NULL DEFAULT 'none',
        link TEXT NOT NULL DEFAULT '',
        price_paise INTEGER,
        starts_at {INT},
        ends_at {INT},
        audience TEXT NOT NULL DEFAULT 'all',
        priority INTEGER NOT NULL DEFAULT 0,
        active INTEGER NOT NULL DEFAULT 1,
        one_per_user INTEGER NOT NULL DEFAULT 1,
        max_uses INTEGER,
        created_at {INT} NOT NULL,
        updated_at {INT} NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS akzsa_offers_active_idx ON akzsa_offers (active, priority)",
]
_schema_lock = threading.Lock()
_schema_for: Optional[object] = None


def database() -> dbmod.Database:
    global _schema_for
    db = quota.database()          # also creates the plan and payment tables this module reads
    if _schema_for is not db:
        with _schema_lock:
            if _schema_for is not db:
                int_type = "BIGINT" if db.pg else "INTEGER"
                with db.tx() as conn:
                    for statement in _DDL:
                        conn.execute(statement.replace("{INT}", int_type))
                db.ensure_column("akzsa_offers", "play_offer_id", "TEXT")
                db.ensure_column("akzsa_offers", "play_base_plan_id", "TEXT")
                _schema_for = db
    return db


def reset_schema_cache() -> None:
    """For tests."""
    global _schema_for
    _schema_for = None


def _now() -> int:
    return int(time.time())


# ---------------------------------------------------------------- validation (admin input)

def _clean(data: Dict[str, Any], existing: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Validates the admin's fields. Raises ValueError with a message the admin can read."""
    merged = dict(existing or {})
    merged.update({k: v for k, v in data.items() if v is not None or k in {"price_paise", "starts_at", "ends_at", "max_uses"}})
    title = str(merged.get("title") or "").strip()
    if not title:
        raise ValueError("The offer needs a title.")
    action = str(merged.get("action") or "none")
    if action not in ACTIONS:
        raise ValueError("Unknown button action.")
    audience = str(merged.get("audience") or "all")
    if audience not in AUDIENCES:
        raise ValueError("Unknown audience.")
    image = str(merged.get("image_url") or "").strip()
    if image and not (image.startswith("https://") and len(image) <= 500):
        raise ValueError("The image address must start with https://")
    link = str(merged.get("link") or "").strip()
    if action == "link":
        if not (link.startswith("https://") or link.startswith("akzsa://")) or len(link) > 500:
            raise ValueError("A link button needs a link starting with https:// or akzsa://")
    elif action != "link":
        link = ""
    price = merged.get("price_paise")
    price = None if price in (None, "") else int(price)
    if price is not None:
        if action not in PLAN_OF_ACTION:
            raise ValueError("Only a Pro button can carry a price.")
        if price < 100:
            raise ValueError("The offer price must be at least 100 paise (Rs 1).")
    play_offer = str(merged.get("play_offer_id") or "").strip()
    play_base = str(merged.get("play_base_plan_id") or "").strip()
    if play_offer or play_base:
        if not (play_offer and play_base):
            raise ValueError("A Google Play offer needs both the offer id and the base plan id.")
        from app import play
        if play.BASE_PLANS.get(PLAN_OF_ACTION.get(action)) != play_base:
            raise ValueError("The base plan id must match the button: monthly or annual.")
        price = None                       # Google Play decides and shows the price
    starts, ends = merged.get("starts_at"), merged.get("ends_at")
    starts = None if starts in (None, "") else int(starts)
    ends = None if ends in (None, "") else int(ends)
    if starts is not None and ends is not None and ends <= starts:
        raise ValueError("The end time must be after the start time.")
    max_uses = merged.get("max_uses")
    max_uses = None if max_uses in (None, "") else int(max_uses)
    if max_uses is not None and max_uses < 1:
        raise ValueError("The maximum number of uses must be at least 1.")
    return {
        "title": title[:80], "text": str(merged.get("text") or "").strip()[:300], "image_url": image,
        "badge": str(merged.get("badge") or "").strip()[:24], "button_label": str(merged.get("button_label") or "").strip()[:30],
        "action": action, "link": link, "price_paise": price, "starts_at": starts, "ends_at": ends, "audience": audience,
        "priority": max(-1000, min(1000, int(merged.get("priority") or 0))), "active": 1 if merged.get("active", True) else 0,
        "one_per_user": 1 if merged.get("one_per_user", True) else 0, "max_uses": max_uses,
        "play_offer_id": play_offer, "play_base_plan_id": play_base,
    }


# ---------------------------------------------------------------- admin operations

def create(data: Dict[str, Any]) -> Dict[str, Any]:
    fields = _clean(data)
    now = _now()
    fields.update(i=uuid.uuid4().hex, c=now)
    with database().tx() as conn:
        conn.execute(
            "INSERT INTO akzsa_offers (id, title, text, image_url, badge, button_label, action, link, price_paise, starts_at, ends_at, audience, "
            "priority, active, one_per_user, max_uses, play_offer_id, play_base_plan_id, created_at, updated_at) VALUES (:i, :title, :text, :image_url, :badge, :button_label, :action, "
            ":link, :price_paise, :starts_at, :ends_at, :audience, :priority, :active, :one_per_user, :max_uses, :play_offer_id, :play_base_plan_id, :c, :c)", fields)
        return conn.one("SELECT * FROM akzsa_offers WHERE id = :i", {"i": fields["i"]})


def update(offer_id: str, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    with database().tx() as conn:
        current = conn.one("SELECT * FROM akzsa_offers WHERE id = :i", {"i": offer_id})
    if current is None:
        return None
    fields = _clean(data, current)
    fields.update(i=offer_id, t=_now())
    with database().tx() as conn:
        conn.execute(
            "UPDATE akzsa_offers SET title = :title, text = :text, image_url = :image_url, badge = :badge, button_label = :button_label, action = :action, "
            "link = :link, price_paise = :price_paise, starts_at = :starts_at, ends_at = :ends_at, audience = :audience, priority = :priority, "
            "active = :active, one_per_user = :one_per_user, max_uses = :max_uses, play_offer_id = :play_offer_id, play_base_plan_id = :play_base_plan_id, updated_at = :t WHERE id = :i", fields)
        return conn.one("SELECT * FROM akzsa_offers WHERE id = :i", {"i": offer_id})


def delete(offer_id: str) -> bool:
    with database().tx() as conn:
        return conn.execute("DELETE FROM akzsa_offers WHERE id = :i", {"i": offer_id}) == 1


def list_all() -> List[Dict[str, Any]]:
    with database().tx() as conn:
        rows = conn.all("SELECT * FROM akzsa_offers ORDER BY priority DESC, created_at DESC")
        for row in rows:
            row["uses"] = _uses(conn, row["id"])
    return rows


def _uses(conn: Any, offer_id: str) -> int:
    row = conn.one("SELECT COUNT(*) AS n FROM akzsa_payments WHERE offer_id = :o AND status IN ('paid', 'refunded')", {"o": offer_id})
    play = conn.one("SELECT COUNT(*) AS n FROM akzsa_play_purchases WHERE offer_id = :o AND state <> 'pending'", {"o": offer_id})
    return (int(row["n"]) if row else 0) + int(play["n"])


def _play_used_up(conn: Any, offer: Dict[str, Any], user_id: str) -> bool:
    if offer["max_uses"] is not None and _uses(conn, offer["id"]) >= offer["max_uses"]:
        return True
    if not offer["one_per_user"]:
        return False
    row = conn.one("SELECT COUNT(*) AS n FROM akzsa_play_purchases WHERE offer_id = :o AND user_id = :u AND state <> 'pending'", {"o": offer["id"], "u": user_id})
    return int(row["n"]) > 0


# ---------------------------------------------------------------- what a person may see and use

def _in_window(offer: Dict[str, Any], now: int) -> bool:
    return bool(offer["active"]) and (offer["starts_at"] is None or offer["starts_at"] <= now) and (offer["ends_at"] is None or offer["ends_at"] > now)


def _audience_ok(offer: Dict[str, Any], plan: str) -> bool:
    return offer["audience"] == "all" or offer["audience"] == plan


def usable_offer(conn: Any, offer_id: str, user_id: str, plan_name: str, user_plan: str, now: Optional[int] = None) -> Dict[str, Any]:
    """The offer, if this person can use it for this plan right now. Raises ValueError with a person-safe message.
    `user_plan` ("free" or "pro") is looked up by the caller BEFORE it opens `conn` (one transaction at a time)."""
    now = now if now is not None else _now()
    offer = conn.one("SELECT * FROM akzsa_offers WHERE id = :i", {"i": offer_id})
    sorry = ValueError("This offer is no longer available.")
    if offer is None or not _in_window(offer, now):
        raise sorry
    if not _audience_ok(offer, user_plan):
        raise sorry
    if PLAN_OF_ACTION.get(offer["action"]) != plan_name or offer["price_paise"] is None:
        raise ValueError("This offer is for a different plan.")
    if offer["max_uses"] is not None and _uses(conn, offer_id) >= offer["max_uses"]:
        raise sorry
    if offer["one_per_user"]:
        used = conn.one("SELECT COUNT(*) AS n FROM akzsa_payments WHERE offer_id = :o AND user_id = :u AND status IN ('paid', 'refunded')", {"o": offer_id, "u": user_id})
        if used and int(used["n"]) > 0:
            raise ValueError("You have already used this offer.")
    return offer


def _card(offer: Dict[str, Any], base_prices: Dict[str, Any]) -> Dict[str, Any]:
    plan = PLAN_OF_ACTION.get(offer["action"])
    card = {
        "id": offer["id"], "title": offer["title"], "text": offer["text"], "image_url": offer["image_url"], "badge": offer["badge"],
        "button_label": offer["button_label"], "action": offer["action"], "link": offer["link"], "plan": plan,
        "ends_at": offer["ends_at"], "price_paise": None, "original_paise": None,
        "play_offer_id": offer.get("play_offer_id") or None, "play_base_plan_id": offer.get("play_base_plan_id") or None,
    }
    if plan and offer["price_paise"] is not None:
        card["price_paise"] = offer["price_paise"]
        card["original_paise"] = base_prices[plan]["amount_paise"]
    return card


def active_for(user_id: str, now: Optional[int] = None) -> List[Dict[str, Any]]:
    from app import billing

    now = now if now is not None else _now()
    plan = quota.plan_of(user_id, now)
    base = billing.prices()
    cards: List[Dict[str, Any]] = []
    with database().tx() as conn:
        rows = conn.all("SELECT * FROM akzsa_offers WHERE active = 1 ORDER BY priority DESC, created_at DESC")
        for offer in rows:
            if not (_in_window(offer, now) and _audience_ok(offer, plan)):
                continue
            if offer.get("play_offer_id") and _play_used_up(conn, offer, user_id):
                continue
            if offer["price_paise"] is not None:
                try:
                    usable_offer(conn, offer["id"], user_id, PLAN_OF_ACTION[offer["action"]], plan, now)
                except ValueError:
                    continue            # used up or already redeemed: do not show a card that would fail at checkout
            cards.append(_card(offer, base))
    return cards[:10]


router = APIRouter(prefix="/v1/offers", tags=["offers"])


@router.get("")
def offers_for_me(user_id: str = Depends(auth_routes.current_user_id)) -> Dict[str, Any]:
    """The active offer cards for this person, best first. The app shows them as they are."""
    return {"offers": active_for(user_id), "server_time": _now()}


def install(app) -> None:
    app.include_router(router)
