"""Notifications: the in-app inbox, push to groups, automatic account messages and scheduled sending.

How it fits together
  * Every message is stored in the INBOX first (one row per person). The push is the "tap on the shoulder"; if a person
    has no device, denied the permission or push is not configured, the message is still in their inbox.
  * The admin writes a notification (title, text, optional link) and picks an AUDIENCE: everyone, free users, Pro users,
    Pro users whose plan ends soon, or one person. Send now or at a chosen time.
  * News and offers respect each person's "offers and news" switch. Account messages (payment, plan ending) do not,
    because they are about the person's own account.
  * Automatic messages: welcome, payment received, Pro ending in 3 days, Pro ended, plan changed by the operator.
    Each is stored with a once-only key, so a repeated webhook or a repeated job run never sends the same one twice.
  * run_jobs() is the heartbeat: it sends due scheduled notifications and the expiry reminders. Call it from the cron
    endpoint (POST /v1/admin/jobs/run) or let the built-in loop do it (AKZSA_SCHEDULER=true).
"""
from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app import accounts, auth_routes, push, quota
from app import db as dbmod

logger = logging.getLogger("akzsa.notifications")

CHANNEL_ACCOUNT = "akzsa_account"     # Android notification channel ids (the app creates both)
CHANNEL_OFFERS = "akzsa_offers"
KINDS = ("account", "news", "offer")
BROADCAST_KINDS = ("news", "offer")  # a broadcast can never pretend to be an account message
AUDIENCES = ("all", "free", "pro", "pro_expiring", "user")
STATUSES = ("draft", "scheduled", "sending", "sent", "cancelled")
SECONDS_PER_DAY = 86_400
BATCH = 200
INBOX_KEEP_DAYS = 90
REMIND_DAYS = 3
TRIAL_REMIND_DAYS = 2

_DDL = [
    """CREATE TABLE IF NOT EXISTS akzsa_notifications (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        link TEXT NOT NULL DEFAULT '',
        audience TEXT NOT NULL,
        audience_value TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        scheduled_at {INT},
        created_by TEXT NOT NULL DEFAULT '',
        created_at {INT} NOT NULL,
        sent_at {INT},
        target_count INTEGER NOT NULL DEFAULT 0,
        pushed_count INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS akzsa_notifications_status_idx ON akzsa_notifications (status, scheduled_at)",
    """CREATE TABLE IF NOT EXISTS akzsa_inbox (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        notification_id TEXT,
        kind TEXT NOT NULL,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        link TEXT NOT NULL DEFAULT '',
        created_at {INT} NOT NULL,
        read_at {INT}
    )""",
    "CREATE INDEX IF NOT EXISTS akzsa_inbox_user_idx ON akzsa_inbox (user_id, created_at)",
    "CREATE UNIQUE INDEX IF NOT EXISTS akzsa_inbox_once ON akzsa_inbox (user_id, notification_id)",
    """CREATE TABLE IF NOT EXISTS akzsa_notif_prefs (
        user_id TEXT PRIMARY KEY,
        offers_news INTEGER NOT NULL DEFAULT 1,
        updated_at {INT} NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS akzsa_auto_events (
        user_id TEXT NOT NULL,
        event_key TEXT NOT NULL,
        created_at {INT} NOT NULL,
        PRIMARY KEY (user_id, event_key)
    )""",
]
_schema_lock = threading.Lock()
_schema_for: Optional[object] = None


def database() -> dbmod.Database:
    """The database, with this module's tables created once per database."""
    global _schema_for
    db = quota.database()          # also creates the plan and payment tables this module reads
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


def _now() -> int:
    return int(time.time())


def _inbox_id() -> str:
    """Sorts by creation time (milliseconds) so "newest first" is exact even for two messages in the same second."""
    return f"{int(time.time() * 1000):013d}{uuid.uuid4().hex[:19]}"


# ---------------------------------------------------------------- audiences

class AudienceError(ValueError):
    pass


def _active_pro_sql() -> str:
    return "SELECT user_id FROM akzsa_subscriptions WHERE plan = 'pro' AND expires_at > :now"


def resolve_audience(conn: Any, audience: str, value: str = "", kind: str = "news", now: Optional[int] = None) -> List[str]:
    """User ids for an audience. News/offers skip people who switched them off."""
    now = now if now is not None else _now()
    params: Dict[str, Any] = {"now": now}
    if audience == "all":
        sql = "SELECT u.id AS id FROM users u"
    elif audience == "pro":
        sql = f"SELECT u.id AS id FROM users u WHERE u.id IN ({_active_pro_sql()})"
    elif audience == "free":
        sql = f"SELECT u.id AS id FROM users u WHERE u.id NOT IN ({_active_pro_sql()})"
    elif audience == "pro_expiring":
        days = _days(value)
        params["until"] = now + days * SECONDS_PER_DAY
        sql = ("SELECT u.id AS id FROM users u WHERE u.id IN "
               "(SELECT user_id FROM akzsa_subscriptions WHERE plan = 'pro' AND expires_at > :now AND expires_at <= :until)")
    elif audience == "user":
        key = (value or "").strip()
        if not key:
            raise AudienceError("Give an email or user id.")
        params["k"] = key.lower()
        params["i"] = key
        sql = "SELECT u.id AS id FROM users u WHERE u.id = :i OR u.email = :k"
    else:
        raise AudienceError("Unknown audience.")
    if kind in BROADCAST_KINDS and audience != "user":
        sql += (" AND u.id NOT IN (SELECT user_id FROM akzsa_notif_prefs WHERE offers_news = 0)" if " WHERE " in sql
                else " WHERE u.id NOT IN (SELECT user_id FROM akzsa_notif_prefs WHERE offers_news = 0)")
    return [row["id"] for row in conn.all(sql, params)]


def _days(value: str) -> int:
    try:
        return min(60, max(1, int(value or REMIND_DAYS)))
    except ValueError:
        return REMIND_DAYS


def count_audience(audience: str, value: str = "", kind: str = "news") -> int:
    with database().tx() as conn:
        return len(resolve_audience(conn, audience, value, kind))


# ---------------------------------------------------------------- creating and sending

def _clean_link(link: str) -> str:
    """Where a tap goes: an in-app screen ("akzsa://pro", "akzsa://offers", "akzsa://inbox") or an https page."""
    link = (link or "").strip()
    if not link:
        return ""
    if link.startswith("akzsa://") and len(link) <= 200:
        return link
    if link.startswith("https://") and len(link) <= 500:
        return link
    raise ValueError("A link must start with https:// or akzsa://")


def create(title: str, body: str, kind: str, audience: str, audience_value: str = "", link: str = "",
           scheduled_at: Optional[int] = None, created_by: str = "") -> Dict[str, Any]:
    title, body = (title or "").strip(), (body or "").strip()
    if not title or not body:
        raise ValueError("A title and a message are needed.")
    if kind not in KINDS:
        raise ValueError("Unknown kind.")
    if audience not in AUDIENCES:
        raise ValueError("Unknown audience.")
    if audience != "user" and kind not in BROADCAST_KINDS:
        raise ValueError("Only news and offers can go to a group. Account messages go to one person.")
    if audience == "user" and not (audience_value or "").strip():
        raise ValueError("Give an email or user id.")
    link = _clean_link(link)
    now = _now()
    status = "draft"
    if scheduled_at is not None:
        if scheduled_at < now - 60:
            raise ValueError("The scheduled time is in the past.")
        status = "scheduled"
    row = {"i": uuid.uuid4().hex, "k": kind, "t": title[:100], "b": body[:500], "l": link, "a": audience,
           "v": (audience_value or "").strip()[:254], "s": status, "sa": scheduled_at, "by": created_by[:60], "c": now}
    with database().tx() as conn:
        conn.execute(
            "INSERT INTO akzsa_notifications (id, kind, title, body, link, audience, audience_value, status, scheduled_at, created_by, created_at) "
            "VALUES (:i, :k, :t, :b, :l, :a, :v, :s, :sa, :by, :c)", row)
        return conn.one("SELECT * FROM akzsa_notifications WHERE id = :i", {"i": row["i"]})


def get(notification_id: str) -> Optional[Dict[str, Any]]:
    with database().tx() as conn:
        return conn.one("SELECT * FROM akzsa_notifications WHERE id = :i", {"i": notification_id})


def history(limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
    with database().tx() as conn:
        return conn.all("SELECT * FROM akzsa_notifications ORDER BY created_at DESC LIMIT :l OFFSET :o",
                        {"l": min(200, max(1, limit)), "o": max(0, offset)})


def cancel(notification_id: str) -> bool:
    """Only a draft or scheduled message can be cancelled; one already sending or sent cannot be taken back."""
    with database().tx() as conn:
        return conn.execute("UPDATE akzsa_notifications SET status = 'cancelled' WHERE id = :i AND status IN ('draft', 'scheduled')",
                            {"i": notification_id}) == 1


def _channel_for(kind: str) -> str:
    return CHANNEL_ACCOUNT if kind == "account" else CHANNEL_OFFERS


def _push_payload(kind: str, link: str, notification_id: str) -> Dict[str, str]:
    data = {"type": kind, "notification_id": notification_id}
    if link:
        data["link"] = link
    return data


def _push_many(db: dbmod.Database, user_ids: List[str], title: str, body: str, data: Dict[str, str], channel: str) -> int:
    """Push to every device of the given people. Returns how many devices accepted it. Dead tokens are removed."""
    client = push.get_client()
    if not client.configured or not user_ids:
        return 0
    tokens: List[str] = []
    with db.tx() as conn:
        for start in range(0, len(user_ids), BATCH):
            chunk = user_ids[start:start + BATCH]
            marks = {f"u{n}": uid for n, uid in enumerate(chunk)}
            rows = conn.all(f"SELECT fcm_token FROM devices WHERE user_id IN ({', '.join(':' + k for k in marks)})", marks)
            tokens.extend(row["fcm_token"] for row in rows)
    sent, dead = 0, []

    def one(token: str) -> Tuple[str, str]:
        return token, client.send(token, title, body, data, channel)

    with ThreadPoolExecutor(max_workers=8) as pool:
        for token, result in pool.map(one, tokens):
            if result == "ok":
                sent += 1
            elif result == "invalid":
                dead.append(token)
    if dead:
        accounts.drop_devices(db, dead)
    return sent


def dispatch(notification_id: str) -> Optional[Dict[str, Any]]:
    """Sends one notification now. Safe to call twice: only the call that wins the claim sends."""
    db = database()
    now = _now()
    with db.tx() as conn:
        claimed = conn.execute("UPDATE akzsa_notifications SET status = 'sending' WHERE id = :i AND status IN ('draft', 'scheduled')", {"i": notification_id})
        row = conn.one("SELECT * FROM akzsa_notifications WHERE id = :i", {"i": notification_id})
    if row is None or claimed != 1:
        return row
    try:
        with db.tx() as conn:
            users = resolve_audience(conn, row["audience"], row["audience_value"], row["kind"], now)
            for start in range(0, len(users), BATCH):
                for uid in users[start:start + BATCH]:
                    conn.execute(
                        "INSERT INTO akzsa_inbox (id, user_id, notification_id, kind, title, body, link, created_at) "
                        "VALUES (:i, :u, :n, :k, :t, :b, :l, :c) ON CONFLICT (user_id, notification_id) DO NOTHING",
                        {"i": _inbox_id(), "u": uid, "n": row["id"], "k": row["kind"], "t": row["title"], "b": row["body"], "l": row["link"], "c": now})
        pushed = _push_many(db, users, row["title"], row["body"], _push_payload(row["kind"], row["link"], row["id"]), _channel_for(row["kind"]))
        status = "sent"
    except Exception:
        logger.exception("notification %s failed while sending", row["id"][:8])
        users, pushed, status = [], 0, "draft"       # nothing half-finished is hidden: it can be sent again
    with db.tx() as conn:
        conn.execute("UPDATE akzsa_notifications SET status = :s, sent_at = :t, target_count = :n, pushed_count = :p WHERE id = :i",
                     {"s": status, "t": _now() if status == "sent" else None, "n": len(users), "p": pushed, "i": row["id"]})
        return conn.one("SELECT * FROM akzsa_notifications WHERE id = :i", {"i": row["id"]})


# ---------------------------------------------------------------- automatic messages

def notify_event(user_id: str, event_key: str, title: str, body: str, link: str = "", kind: str = "account",
                 push_it: bool = True) -> bool:
    """One message to one person, once per event_key. Returns False if this event was already sent.
    Never raises: a notification problem must not break a payment or a signup."""
    try:
        db = database()
        now = _now()
        with db.tx() as conn:
            if conn.one("SELECT 1 AS x FROM akzsa_auto_events WHERE user_id = :u AND event_key = :k", {"u": user_id, "k": event_key}):
                return False
            if conn.one("SELECT 1 AS x FROM users WHERE id = :u", {"u": user_id}) is None:
                return False
            conn.execute("INSERT INTO akzsa_auto_events (user_id, event_key, created_at) VALUES (:u, :k, :t)", {"u": user_id, "k": event_key, "t": now})
            conn.execute(
                "INSERT INTO akzsa_inbox (id, user_id, notification_id, kind, title, body, link, created_at) VALUES (:i, :u, NULL, :k, :t, :b, :l, :c)",
                {"i": _inbox_id(), "u": user_id, "k": kind, "t": title[:100], "b": body[:500], "l": link, "c": now})
        if push_it:
            _push_many(db, [user_id], title, body, _push_payload(kind, link, event_key), _channel_for(kind))
        return True
    except Exception as error:
        if dbmod.is_integrity_error(error):
            return False
        logger.exception("could not send event %s", event_key.split(":")[0])
        return False


def _date(epoch: int) -> str:
    return datetime.fromtimestamp(epoch + 19_800, timezone.utc).strftime("%d %b %Y")


def welcome(user_id: str) -> bool:
    return notify_event(user_id, "welcome", "Welcome to AKZSA", "Type, talk and write faster in any app. Tap to see what Pro adds.", "akzsa://pro")


def payment_success(user_id: str, payment_id: str, expires_at: int) -> bool:
    return notify_event(user_id, f"paid:{payment_id}", "Payment received - Pro is on",
                        f"Thank you! AKZSA Pro is active until {_date(expires_at)}.", "akzsa://pro")


def payment_refunded(user_id: str, payment_id: str) -> bool:
    return notify_event(user_id, f"refund:{payment_id}", "Your refund is on its way",
                        "Your payment was refunded. Your Pro time has been adjusted.", "akzsa://pro")


def plan_changed(user_id: str, event_key: str, title: str, body: str) -> bool:
    return notify_event(user_id, event_key, title, body, "akzsa://pro")


def _expiry_reminders(now: int) -> int:
    """Pro ending within REMIND_DAYS and Pro that ended in the last REMIND_DAYS. One message per person per expiry date."""
    db = database()
    with db.tx() as conn:
        ending = conn.all("SELECT user_id, expires_at FROM akzsa_subscriptions WHERE plan = 'pro' AND expires_at > :n AND expires_at <= :u",
                          {"n": now, "u": now + REMIND_DAYS * SECONDS_PER_DAY})
        ended = conn.all("SELECT user_id, expires_at FROM akzsa_subscriptions WHERE plan = 'pro' AND expires_at <= :n AND expires_at > :o",
                         {"n": now, "o": now - REMIND_DAYS * SECONDS_PER_DAY})
    with db.tx() as conn:
        # Skip people who already have later Pro time (for example a Google Play subscription).
        ending = [r for r in ending if quota.pro_until(conn, r["user_id"], now) <= r["expires_at"]]
        ended = [r for r in ended if not quota.pro_until(conn, r["user_id"], now)]
        trials = {r["user_id"] for r in ending + ended if quota.on_trial(conn, r["user_id"], r["expires_at"])}
    sent = 0
    for row in ending:
        if row["user_id"] in trials:
            if row["expires_at"] - now <= TRIAL_REMIND_DAYS * SECONDS_PER_DAY:
                left = max(1, -(-(row["expires_at"] - now) // SECONDS_PER_DAY))
                sent += notify_event(row["user_id"], f"trial_expiring:{row['expires_at']}", "Your free trial ends soon",
                                     f"Your AKZSA Pro trial ends on {_date(row['expires_at'])} ({left} day{'s' if left != 1 else ''} left). Upgrade to keep the higher limits.", "akzsa://pro")
            continue
        left = max(1, -(-(row["expires_at"] - now) // SECONDS_PER_DAY))
        sent += notify_event(row["user_id"], f"expiring:{row['expires_at']}", "Your Pro ends soon",
                             f"AKZSA Pro ends on {_date(row['expires_at'])} ({left} day{'s' if left != 1 else ''} left). Renew to keep the higher limits.", "akzsa://pro")
    for row in ended:
        if row["user_id"] in trials:
            sent += notify_event(row["user_id"], f"trial_expired:{row['expires_at']}", "Your free trial has ended",
                                 "You are back on the free plan. Upgrade any time to get Pro again.", "akzsa://pro")
            continue
        sent += notify_event(row["user_id"], f"expired:{row['expires_at']}", "Your Pro has ended",
                             "You are back on the free plan. Renew any time to get Pro again.", "akzsa://pro")
    return sent


def run_jobs(now: Optional[int] = None) -> Dict[str, int]:
    """Everything that should happen on a timer. Safe to run as often as you like and from two places at once."""
    now = now if now is not None else _now()
    db = database()
    with db.tx() as conn:
        due = [r["id"] for r in conn.all("SELECT id FROM akzsa_notifications WHERE status = 'scheduled' AND scheduled_at <= :n ORDER BY scheduled_at LIMIT 20", {"n": now})]
    sent = 0
    for notification_id in due:
        result = dispatch(notification_id)
        sent += 1 if result and result["status"] == "sent" else 0
    reminders = _expiry_reminders(now)
    with db.tx() as conn:
        cutoff = now - INBOX_KEEP_DAYS * SECONDS_PER_DAY
        removed = conn.execute("DELETE FROM akzsa_inbox WHERE created_at < :c", {"c": cutoff})
        conn.execute("DELETE FROM akzsa_auto_events WHERE created_at < :c", {"c": cutoff})
    return {"scheduled_sent": sent, "reminders": reminders, "inbox_pruned": removed}


def purge_user(db: dbmod.Database, user_id: str) -> None:
    """Account deletion: the person's inbox, switches and event log go too."""
    try:
        database()
        with db.tx() as conn:
            for table in ("akzsa_inbox", "akzsa_notif_prefs", "akzsa_auto_events"):
                conn.execute(f"DELETE FROM {table} WHERE user_id = :u", {"u": user_id})
    except Exception:
        logger.warning("could not purge notification rows for a deleted account")


# ---------------------------------------------------------------- built-in timer (optional)

_loop_started = False


def start_scheduler(interval_s: int = 300) -> None:
    """Runs run_jobs() every few minutes in a background thread. Turn on with AKZSA_SCHEDULER=true.
    If the host puts the server to sleep when idle, use the cron endpoint instead (or as well)."""
    global _loop_started
    if _loop_started:
        return
    _loop_started = True

    def loop() -> None:
        time.sleep(20)
        while True:
            try:
                run_jobs()
            except Exception:
                logger.exception("scheduled jobs failed")
            time.sleep(interval_s)

    threading.Thread(target=loop, name="akzsa-jobs", daemon=True).start()


def scheduler_wanted() -> bool:
    default = "true" if os.getenv("AKZSA_ENV", "development").strip().lower() == "production" else "false"
    return os.getenv("AKZSA_SCHEDULER", default).strip().lower() in {"1", "true", "yes", "on"}


# ---------------------------------------------------------------- routes for the app (signed-in person)

router = APIRouter(prefix="/v1/notifications", tags=["notifications"])


def _public(row: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": row["id"], "kind": row["kind"], "title": row["title"], "body": row["body"], "link": row["link"],
            "created_at": row["created_at"], "read": row["read_at"] is not None}


@router.get("")
def inbox(limit: int = 30, before: Optional[int] = None, user_id: str = Depends(auth_routes.current_user_id)) -> Dict[str, Any]:
    """The person's messages, newest first. Pass before=<created_at of the last item> for the next page."""
    params: Dict[str, Any] = {"u": user_id, "l": min(100, max(1, limit))}
    sql = "SELECT * FROM akzsa_inbox WHERE user_id = :u"
    if before is not None:
        sql += " AND created_at < :b"
        params["b"] = before
    with database().tx() as conn:
        rows = conn.all(sql + " ORDER BY created_at DESC, id DESC LIMIT :l", params)
        unread = conn.one("SELECT COUNT(*) AS n FROM akzsa_inbox WHERE user_id = :u AND read_at IS NULL", {"u": user_id})["n"]
    return {"items": [_public(r) for r in rows], "unread": int(unread)}


@router.get("/unread-count")
def unread_count(user_id: str = Depends(auth_routes.current_user_id)) -> Dict[str, int]:
    with database().tx() as conn:
        return {"unread": int(conn.one("SELECT COUNT(*) AS n FROM akzsa_inbox WHERE user_id = :u AND read_at IS NULL", {"u": user_id})["n"])}


class ReadIn(BaseModel):
    ids: List[str] = Field(default_factory=list, max_length=100)
    all: bool = False


@router.post("/read")
def mark_read(body: ReadIn, user_id: str = Depends(auth_routes.current_user_id)) -> Dict[str, int]:
    now = _now()
    with database().tx() as conn:
        if body.all:
            changed = conn.execute("UPDATE akzsa_inbox SET read_at = :t WHERE user_id = :u AND read_at IS NULL", {"t": now, "u": user_id})
        else:
            changed = 0
            for item_id in body.ids:
                changed += conn.execute("UPDATE akzsa_inbox SET read_at = :t WHERE id = :i AND user_id = :u AND read_at IS NULL", {"t": now, "i": item_id, "u": user_id})
        unread = conn.one("SELECT COUNT(*) AS n FROM akzsa_inbox WHERE user_id = :u AND read_at IS NULL", {"u": user_id})["n"]
    return {"changed": changed, "unread": int(unread)}


@router.delete("/{item_id}")
def delete_item(item_id: str, user_id: str = Depends(auth_routes.current_user_id)) -> Dict[str, bool]:
    with database().tx() as conn:
        conn.execute("DELETE FROM akzsa_inbox WHERE id = :i AND user_id = :u", {"i": item_id, "u": user_id})
    return {"ok": True}


class PrefsIn(BaseModel):
    offers_news: bool


@router.get("/prefs")
def get_prefs(user_id: str = Depends(auth_routes.current_user_id)) -> Dict[str, bool]:
    with database().tx() as conn:
        row = conn.one("SELECT offers_news FROM akzsa_notif_prefs WHERE user_id = :u", {"u": user_id})
    return {"offers_news": True if row is None else bool(row["offers_news"])}


@router.put("/prefs")
def set_prefs(body: PrefsIn, user_id: str = Depends(auth_routes.current_user_id)) -> Dict[str, bool]:
    with database().tx() as conn:
        conn.execute(
            "INSERT INTO akzsa_notif_prefs (user_id, offers_news, updated_at) VALUES (:u, :o, :t) "
            "ON CONFLICT (user_id) DO UPDATE SET offers_news = excluded.offers_news, updated_at = excluded.updated_at",
            {"u": user_id, "o": 1 if body.offers_news else 0, "t": _now()})
    return {"offers_news": body.offers_news}


def install(app) -> None:
    app.include_router(router)
    if scheduler_wanted():
        start_scheduler()
