"""Free / Pro plans and daily usage limits.

Everything that costs money (cloud voice, AI tools, AI chat, phonetic typing) is counted per ACCOUNT per day (India
time, resets at midnight IST) in the database, so a restart or a second server instance can never reset anybody's
count. The Android app only DISPLAYS these numbers; it is never trusted to enforce them.

Rules
  * Typing, emoji, GIFs, clipboard and on-device voice are never counted.
  * mic    = seconds of audio actually transcribed (live dictation included). Pro also has a monthly cap.
  * tools  = rewrite / grammar / reply / structure cost 1, translate costs 3 (Sarvam translation is the costly one).
  * chat   = one AI chat message. The helper calls around a chat message are not charged, but are blocked when empty.
  * chars  = NEW characters sent to phonetic typing (cached words are free).
  * cmd    = hidden safety cap on voice-command interpretation (not shown to people).
  * Charges happen before the work (atomically, so two parallel requests cannot both slip through) and are refunded
    when the request fails (status >= 400), so a failed call never costs the person anything.
  * Limits can be changed with environment variables, e.g. AKZSA_FREE_TOOLS=30 (see .env.additions).
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import hmac
import io
import logging
import os
import threading
import time
import wave
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Request
from fastapi.responses import JSONResponse

from app import db as dbmod
from app import security, settings

logger = logging.getLogger("akzsa.quota")

IST_OFFSET_S = 19_800
SECONDS_PER_DAY = 86_400

_DEFAULTS: Dict[str, Dict[str, int]] = {
    "free": {"mic": 240, "tools": 30, "chat": 15, "chars": 1_000, "cmd": 200, "mic_month": 0},
    "pro": {"mic": 900, "tools": 150, "chat": 100, "chars": 10_000, "cmd": 1_000, "mic_month": 15_000},
}
TOOL_WEIGHTS = {"translate": 3}
LABELS = {
    "mic": "cloud voice time",
    "tools": "AI tools",
    "chat": "AI chat messages",
    "chars": "phonetic typing",
    "cmd": "voice commands",
}

_clock = time.time          # tests replace this


def _now() -> int:
    return int(_clock())


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, str(default)).strip()))
    except ValueError:
        return default


def normalise_plan(plan: Optional[str]) -> str:
    return "pro" if plan == "pro" else "free"


def limits_for(plan: str) -> Dict[str, Any]:
    plan = normalise_plan(plan)
    out: Dict[str, Any] = {k: max(0, settings.get_int(f"AKZSA_{plan.upper()}_{k.upper()}", v)) for k, v in _DEFAULTS[plan].items()}
    out["search"] = plan == "pro"
    return out


# ---------------------------------------------------------------- time (India)

def day_key(now: Optional[int] = None) -> str:
    return datetime.fromtimestamp((now if now is not None else _now()) + IST_OFFSET_S, timezone.utc).strftime("%Y-%m-%d")


def next_reset(now: Optional[int] = None) -> int:
    now = now if now is not None else _now()
    start = ((now + IST_OFFSET_S) // SECONDS_PER_DAY) * SECONDS_PER_DAY - IST_OFFSET_S
    return start + SECONDS_PER_DAY


def _month_range(now: Optional[int] = None) -> Tuple[str, str]:
    day = day_key(now)
    return day[:7] + "-01", day[:7] + "-31"


# ---------------------------------------------------------------- schema

_DDL = [
    """CREATE TABLE IF NOT EXISTS akzsa_subscriptions (
        user_id TEXT PRIMARY KEY,
        plan TEXT NOT NULL,
        expires_at {INT} NOT NULL,
        updated_at {INT} NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS akzsa_usage (
        user_id TEXT NOT NULL,
        day TEXT NOT NULL,
        kind TEXT NOT NULL,
        amount INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, day, kind)
    )""",
    """CREATE TABLE IF NOT EXISTS akzsa_payments (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        plan TEXT NOT NULL,
        amount_paise INTEGER NOT NULL,
        link_id TEXT UNIQUE,
        rzp_payment_id TEXT UNIQUE,
        status TEXT NOT NULL,
        created_at {INT} NOT NULL,
        paid_at {INT}
    )""",
    """CREATE TABLE IF NOT EXISTS akzsa_play_purchases (
        token_hash TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        base_plan TEXT NOT NULL,
        offer_id TEXT,
        state TEXT NOT NULL,
        expires_at {INT} NOT NULL,
        updated_at {INT} NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS akzsa_trial_users (
        user_id TEXT PRIMARY KEY,
        expires_at {INT} NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS akzsa_trials (
        id_hash TEXT PRIMARY KEY,
        created_at {INT} NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS akzsa_play_user_idx ON akzsa_play_purchases (user_id)",
    "CREATE INDEX IF NOT EXISTS akzsa_payments_user_idx ON akzsa_payments (user_id)",
    "CREATE INDEX IF NOT EXISTS akzsa_usage_day_idx ON akzsa_usage (day)",
]
_schema_lock = threading.Lock()
_schema_for: Optional[object] = None


def database() -> dbmod.Database:
    database = dbmod.get_database()
    global _schema_for
    if _schema_for is not database:
        with _schema_lock:
            if _schema_for is not database:
                int_type = "BIGINT" if database.pg else "INTEGER"
                with database.tx() as conn:
                    for statement in _DDL:
                        conn.execute(statement.replace("{INT}", int_type))
                # Added after the first release: which offer a payment used, and refund bookkeeping.
                database.ensure_column("akzsa_payments", "offer_id", "TEXT")
                database.ensure_column("akzsa_payments", "refunded_at", int_type)
                database.ensure_column("akzsa_payments", "refund_paise", "INTEGER")
                database.ensure_column("akzsa_payments", "days_added", "INTEGER")
                _schema_for = database
    return database


# ---------------------------------------------------------------- plans and usage

PLAY_ENTITLED = ("active", "grace", "canceled")      # "canceled" keeps Pro until the paid period ends


def pro_until(conn, user_id: str, now: int) -> int:
    """When Pro ends (0 = not Pro): the later of Razorpay/admin time and a live Google Play subscription."""
    sub = conn.one("SELECT plan, expires_at FROM akzsa_subscriptions WHERE user_id = :u", {"u": user_id})
    own = int(sub["expires_at"]) if sub and sub["plan"] == "pro" else 0
    play = conn.one("SELECT COALESCE(MAX(expires_at), 0) AS e FROM akzsa_play_purchases WHERE user_id = :u AND state IN ('active', 'grace', 'canceled')", {"u": user_id})
    end = max(own, int(play["e"]))
    return end if end > now else 0


def plan_of(user_id: str, now: Optional[int] = None) -> str:
    now = now if now is not None else _now()
    with database().tx() as conn:
        return "pro" if pro_until(conn, user_id, now) else "free"


def _used(conn, user_id: str, day: str, kind: str) -> int:
    row = conn.one("SELECT amount FROM akzsa_usage WHERE user_id = :u AND day = :d AND kind = :k", {"u": user_id, "d": day, "k": kind})
    return int(row["amount"]) if row else 0


def _month_used(conn, user_id: str, kind: str, now: int) -> int:
    start, end = _month_range(now)
    row = conn.one(
        "SELECT COALESCE(SUM(amount), 0) AS s FROM akzsa_usage WHERE user_id = :u AND kind = :k AND day >= :a AND day <= :b",
        {"u": user_id, "k": kind, "a": start, "b": end},
    )
    return int(row["s"]) if row else 0


def try_charge(user_id: str, kind: str, amount: int, now: Optional[int] = None) -> Tuple[bool, int, int, str]:
    """Atomically adds `amount` when it fits in today's limit. Returns (charged, used_after, limit, plan)."""
    now = now if now is not None else _now()
    day = day_key(now)
    with database().tx() as conn:
        plan = "pro" if pro_until(conn, user_id, now) else "free"
        limit = int(limits_for(plan)[kind])
        if limit <= 0 or amount > limit:
            return False, _used(conn, user_id, day, kind), limit, plan
        conn.execute(
            "INSERT INTO akzsa_usage (user_id, day, kind, amount) VALUES (:u, :d, :k, 0) ON CONFLICT (user_id, day, kind) DO NOTHING",
            {"u": user_id, "d": day, "k": kind},
        )
        changed = conn.execute(
            "UPDATE akzsa_usage SET amount = amount + :n WHERE user_id = :u AND day = :d AND kind = :k AND amount + :n <= :lim",
            {"n": amount, "u": user_id, "d": day, "k": kind, "lim": limit},
        )
        return changed == 1, _used(conn, user_id, day, kind), limit, plan


def refund(user_id: str, kind: str, amount: int, day: str) -> None:
    with database().tx() as conn:
        conn.execute(
            "UPDATE akzsa_usage SET amount = CASE WHEN amount >= :n THEN amount - :n ELSE 0 END WHERE user_id = :u AND day = :d AND kind = :k",
            {"n": amount, "u": user_id, "d": day, "k": kind},
        )


def remaining(user_id: str, kind: str, now: Optional[int] = None) -> int:
    now = now if now is not None else _now()
    with database().tx() as conn:
        plan = "pro" if pro_until(conn, user_id, now) else "free"
        lim = limits_for(plan)
        left = int(lim[kind]) - _used(conn, user_id, day_key(now), kind)
        if kind == "mic" and int(lim.get("mic_month", 0)) > 0:
            left = min(left, int(lim["mic_month"]) - _month_used(conn, user_id, "mic", now))
    return max(0, left)


def mic_remaining(user_id: str) -> Optional[int]:
    """Seconds of cloud voice left today (None when there is no account to count against, e.g. the legacy token)."""
    if not user_id:
        return None
    return remaining(user_id, "mic")


def add_mic_seconds(user_id: str, seconds: int, now: Optional[int] = None) -> None:
    """Voice length is only known after the work, so it is added afterwards and never goes above the daily limit."""
    if not user_id or seconds <= 0:
        return
    now = now if now is not None else _now()
    day = day_key(now)
    with database().tx() as conn:
        plan = "pro" if pro_until(conn, user_id, now) else "free"
        limit = int(limits_for(plan)["mic"])
        conn.execute(
            "INSERT INTO akzsa_usage (user_id, day, kind, amount) VALUES (:u, :d, 'mic', 0) ON CONFLICT (user_id, day, kind) DO NOTHING",
            {"u": user_id, "d": day},
        )
        conn.execute("UPDATE akzsa_usage SET amount = amount + :n WHERE user_id = :u AND day = :d AND kind = 'mic'", {"n": int(seconds), "u": user_id, "d": day})
        conn.execute("UPDATE akzsa_usage SET amount = :lim WHERE user_id = :u AND day = :d AND kind = 'mic' AND amount > :lim", {"lim": limit, "u": user_id, "d": day})


def trial_available(user_id: str) -> bool:
    """True when this account can still claim the free trial (same rules as start_trial)."""
    if not trial_days():
        return False
    key = security.jwt_secret().encode("utf-8")
    with database().tx() as conn:
        user = conn.one("SELECT email, phone FROM users WHERE id = :u", {"u": user_id})
        if user is None or conn.one("SELECT 1 AS x FROM akzsa_subscriptions WHERE user_id = :u", {"u": user_id}):
            return False
        ids = [f"email:{user['email'].strip().lower()}"] + ([f"phone:{user['phone']}"] if user["phone"] else [])
        return not any(
            conn.one("SELECT 1 AS x FROM akzsa_trials WHERE id_hash = :h",
                     {"h": hmac.new(key, f"trial:{i}".encode("utf-8"), hashlib.sha256).hexdigest()})
            for i in ids
        )


def snapshot(user_id: str, now: Optional[int] = None) -> Dict[str, Any]:
    now = now if now is not None else _now()
    day = day_key(now)
    with database().tx() as conn:
        until = pro_until(conn, user_id, now)
        pro = bool(until)
        trial = pro and on_trial(conn, user_id, until)
        plan = "pro" if pro else "free"
        lim = limits_for(plan)
        used = {k: _used(conn, user_id, day, k) for k in ("mic", "tools", "chat", "chars")}
        month_used = _month_used(conn, user_id, "mic", now)
    offer = not pro and trial_available(user_id)
    return {
        "trial_available": offer,
        "trial_days": trial_days(),
        "plan": plan,
        "pro": pro,
        "trial": trial,
        "expires_at": until if pro else None,
        "resets_at": next_reset(now),
        "limits": {k: lim[k] for k in ("mic", "tools", "chat", "chars")} | {"mic_month": lim["mic_month"], "web_search": lim["search"]},
        "used": used | {"mic_month": month_used},
    }


def grant_pro(user_id: str, days: int, now: Optional[int] = None) -> int:
    """Adds `days` of Pro (after any Pro time already left). Returns the new expiry (epoch seconds)."""
    now = now if now is not None else _now()
    with database().tx() as conn:
        row = conn.one("SELECT expires_at FROM akzsa_subscriptions WHERE user_id = :u", {"u": user_id})
        base = max(now, int(row["expires_at"])) if row else now
        expires = base + int(days) * SECONDS_PER_DAY
        conn.execute(
            "INSERT INTO akzsa_subscriptions (user_id, plan, expires_at, updated_at) VALUES (:u, 'pro', :e, :t) "
            "ON CONFLICT (user_id) DO UPDATE SET plan = 'pro', expires_at = excluded.expires_at, updated_at = excluded.updated_at",
            {"u": user_id, "e": expires, "t": now},
        )
    return expires


def trial_days() -> int:
    """Length of the free Pro trial for a new account. AKZSA_TRIAL_DAYS=0 turns it off."""
    return max(0, _env_int("AKZSA_TRIAL_DAYS", 30))


def start_trial(user_id: str, email: str, phone: Optional[str] = None, now: Optional[int] = None) -> int:
    """Gives a new account its free Pro days, once per email and once per phone number.

    Only keyed hashes are kept, and they stay after account deletion, so deleting and signing up again
    does not start a second trial. Returns the expiry (epoch seconds), or 0 when no trial was given.
    """
    days, now = trial_days(), now if now is not None else _now()
    if not days:
        return 0
    key = security.jwt_secret().encode("utf-8")
    ids = [f"email:{email.strip().lower()}"] + ([f"phone:{phone}"] if phone else [])
    hashes = [hmac.new(key, f"trial:{i}".encode("utf-8"), hashlib.sha256).hexdigest() for i in ids]
    expires = now + days * SECONDS_PER_DAY
    with database().tx() as conn:
        if any(conn.one("SELECT 1 AS x FROM akzsa_trials WHERE id_hash = :h", {"h": h}) for h in hashes):
            return 0
        for h in hashes:
            conn.execute("INSERT INTO akzsa_trials (id_hash, created_at) VALUES (:h, :t)", {"h": h, "t": now})
        conn.execute(
            "INSERT INTO akzsa_subscriptions (user_id, plan, expires_at, updated_at) VALUES (:u, 'pro', :e, :t) "
            "ON CONFLICT (user_id) DO NOTHING",
            {"u": user_id, "e": expires, "t": now},
        )
        conn.execute("INSERT INTO akzsa_trial_users (user_id, expires_at) VALUES (:u, :e) ON CONFLICT (user_id) DO NOTHING",
                     {"u": user_id, "e": expires})
    return expires


def on_trial(conn, user_id: str, until: int) -> bool:
    """True while the Pro end date is still the trial's (buying or granting time moves it)."""
    row = conn.one("SELECT expires_at FROM akzsa_trial_users WHERE user_id = :u", {"u": user_id})
    return bool(row) and int(row["expires_at"]) == until


def revoke_pro(user_id: str) -> None:
    with database().tx() as conn:
        conn.execute("DELETE FROM akzsa_subscriptions WHERE user_id = :u", {"u": user_id})


def purge_user(db: dbmod.Database, user_id: str) -> None:
    """Account deletion: usage and plan rows go too. Payment rows stay (tax records) but only hold the opaque user id."""
    try:
        database()
        with db.tx() as conn:
            conn.execute("DELETE FROM akzsa_usage WHERE user_id = :u", {"u": user_id})
            conn.execute("DELETE FROM akzsa_subscriptions WHERE user_id = :u", {"u": user_id})
            conn.execute("DELETE FROM akzsa_trial_users WHERE user_id = :u", {"u": user_id})
    except Exception:
        logger.warning("could not purge usage rows for a deleted account")


# ---------------------------------------------------------------- errors people see

class QuotaExceeded(Exception):
    def __init__(self, kind: str, limit: int, used: int, plan: str):
        super().__init__(kind)
        self.kind, self.limit, self.used, self.plan = kind, limit, used, plan


def _fmt(kind: str, value: int) -> str:
    if kind == "mic":
        return f"{max(1, value // 60)} min"
    return str(value)


def exceeded_message(kind: str, limit: int, plan: str) -> str:
    label = LABELS.get(kind, kind)
    if plan == "pro":
        return f"You have reached today's {label} limit ({_fmt(kind, limit)}). It resets at midnight (IST)."
    pro_limit = limits_for("pro")[kind]
    return (f"You have used today's free {label} ({_fmt(kind, limit)}). It resets at midnight (IST). "
            f"AKZSA Pro gives you {_fmt(kind, pro_limit)} a day.")


def exceeded_payload(error: QuotaExceeded) -> Dict[str, Any]:
    now = _now()
    return {
        "detail": exceeded_message(error.kind, error.limit, error.plan),
        "code": "quota_exceeded",
        "kind": error.kind,
        "plan": error.plan,
        "limit": error.limit,
        "used": error.used,
        "resets_at": next_reset(now),
    }


async def handle_exceeded(_request: Request, error: QuotaExceeded) -> JSONResponse:
    payload = exceeded_payload(error)
    retry = max(1, payload["resets_at"] - _now())
    return JSONResponse(status_code=429, content=payload, headers={"Retry-After": str(retry)})


# ---------------------------------------------------------------- request hooks (FastAPI dependencies)

_REQ: "contextvars.ContextVar[Optional[Request]]" = contextvars.ContextVar("akzsa_quota_request", default=None)


async def identify(request: Request) -> str:
    """Who is asking? Remembers the account and plan for this request. Anyone without a valid login token is not
    counted here (the route's own token check still rejects them)."""
    user_id = security.user_id_from_header(request.headers.get("authorization") or "") or ""
    request.state.quota_user = user_id
    request.state.quota_charges = []
    request.state.quota_plan = None
    _REQ.set(request)
    if user_id:
        request.state.quota_plan = await asyncio.to_thread(plan_of, user_id)
    return user_id


async def _charge(request: Request, user_id: str, kind: str, amount: int) -> None:
    if not user_id:
        return
    ok, used, limit, plan = await asyncio.to_thread(try_charge, user_id, kind, amount)
    if not ok:
        raise QuotaExceeded(kind, limit, used, plan)
    request.state.quota_charges.append((user_id, kind, amount, day_key()))


async def gate_mic(request: Request) -> None:
    user_id = await identify(request)
    if user_id:
        left = await asyncio.to_thread(remaining, user_id, "mic")
        if left <= 0:
            plan = request.state.quota_plan or "free"
            raise QuotaExceeded("mic", int(limits_for(plan)["mic"]), int(limits_for(plan)["mic"]), plan)


async def identify_only(request: Request) -> None:
    await identify(request)


async def charge_tool(request: Request) -> None:
    user_id = await identify(request)
    weight = 1
    try:
        body = await request.json()
        if isinstance(body, dict):
            weight = TOOL_WEIGHTS.get(str(body.get("task") or ""), 1)
    except Exception:
        weight = 1
    await _charge(request, user_id, "tools", weight)


async def charge_chat(request: Request) -> None:
    await _charge(request, await identify(request), "chat", 1)


async def charge_command(request: Request) -> None:
    await _charge(request, await identify(request), "cmd", 1)


async def gate_chat_helper(request: Request) -> None:
    """The small helper calls around a chat message cost nothing, but stop when the chat allowance is empty."""
    user_id = await identify(request)
    if user_id:
        left = await asyncio.to_thread(remaining, user_id, "chat")
        if left <= 0:
            plan = request.state.quota_plan or "free"
            limit = int(limits_for(plan)["chat"])
            raise QuotaExceeded("chat", limit, limit, plan)


def web_search_allowed() -> bool:
    """Web search is a Pro feature. Requests that are not tied to an account keep the old behaviour."""
    request = _REQ.get()
    plan = getattr(getattr(request, "state", None), "quota_plan", None) if request is not None else None
    return plan is None or plan == "pro"


async def charge_chars(count: int) -> None:
    """Phonetic typing: only words that were NOT in the server's cache cost anything."""
    request = _REQ.get()
    if request is None:
        return
    await _charge(request, getattr(request.state, "quota_user", ""), "chars", max(1, int(count)))


# ---------------------------------------------------------------- measuring voice

def measure_seconds(audio: bytes, content_type: str = "") -> int:
    """Length of an audio clip in whole seconds (rounded up, at least 1). WAV is read exactly, other formats are
    decoded with ffmpeg when it is available, otherwise estimated from the size (about 8 KB per second)."""
    try:
        with wave.open(io.BytesIO(audio)) as w:
            rate = w.getframerate()
            if rate > 0:
                return max(1, int(-(-w.getnframes() // rate)))
    except Exception:
        pass
    try:
        from app import audio_chunks
        pcm = audio_chunks.decode_to_pcm(audio)
        if pcm:
            return max(1, int(-(-len(pcm) // (2 * audio_chunks.PCM_RATE))))
    except Exception:
        pass
    return max(1, int(-(-len(audio) // 8000)))


async def charge_mic_seconds(audio: bytes, content_type: str, known_seconds: Optional[float] = None) -> None:
    request = _REQ.get()
    user_id = getattr(getattr(request, "state", None), "quota_user", "") if request is not None else ""
    if not user_id:
        return
    seconds = int(-(-known_seconds // 1)) if known_seconds else await asyncio.to_thread(measure_seconds, audio, content_type)
    await asyncio.to_thread(add_mic_seconds, user_id, seconds)


def charge_mic_seconds_for(user_id: str, seconds: float) -> None:
    if user_id and seconds and seconds > 0:
        add_mic_seconds(user_id, int(-(-seconds // 1)))


def mic_limit_text(user_id: str) -> str:
    plan = plan_of(user_id) if user_id else "free"
    limit = int(limits_for(plan)["mic"])
    return exceeded_message("mic", limit, plan)


# ---------------------------------------------------------------- failed calls cost nothing

def install_refund(app) -> None:
    @app.middleware("http")
    async def quota_refund(request: Request, call_next):
        response = await call_next(request)
        charges: List[Tuple[str, str, int, str]] = getattr(request.state, "quota_charges", None) or []
        if charges and response.status_code >= 400:
            for user_id, kind, amount, day in charges:
                try:
                    await asyncio.to_thread(refund, user_id, kind, amount, day)
                except Exception:
                    logger.warning("quota refund failed")
        return response
