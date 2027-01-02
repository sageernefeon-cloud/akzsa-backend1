"""In-app ratings and feedback: signed-in users send them, the operator reads them in the admin panel."""
from __future__ import annotations

import time
import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app import admin_api, auth_routes, limits
from app import db as dbmod
from app.accounts import AccountError

router = APIRouter(tags=["feedback"])
SENDS = limits.SlidingWindowLimiter(5, 3600)  # per account

_DDL = [
    """CREATE TABLE IF NOT EXISTS akzsa_feedback (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        rating INTEGER NOT NULL DEFAULT 0,
        message TEXT NOT NULL DEFAULT '',
        app_version TEXT NOT NULL DEFAULT '',
        device TEXT NOT NULL DEFAULT '',
        done INTEGER NOT NULL DEFAULT 0,
        created_at {INT} NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS akzsa_feedback_at_idx ON akzsa_feedback (created_at)",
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


class FeedbackIn(BaseModel):
    rating: int = Field(default=0, ge=0, le=5)  # 0 = no stars chosen
    message: str = Field(default="", max_length=2000)
    app_version: str = Field(default="", max_length=40)
    device: str = Field(default="", max_length=120)


@router.post("/v1/feedback")
def send_feedback(body: FeedbackIn, user_id: str = Depends(auth_routes.current_user_id)) -> Dict[str, Any]:
    message = body.message.strip()
    if not body.rating and not message:
        raise AccountError(400, "Choose a star rating or write a message.")
    allowed, wait = SENDS.check(user_id)
    if not allowed:
        raise AccountError(429, "You have sent several already. Try again later.", retry_after=wait)
    with _db().tx() as conn:
        conn.execute("INSERT INTO akzsa_feedback (id, user_id, rating, message, app_version, device, done, created_at) "
                     "VALUES (:i, :u, :r, :m, :v, :d, 0, :t)",
                     {"i": uuid.uuid4().hex, "u": user_id, "r": body.rating, "m": message,
                      "v": body.app_version.strip(), "d": body.device.strip(), "t": int(time.time())})
    return {"ok": True}


@router.get("/v1/admin/feedback", include_in_schema=False)
def list_feedback(show: str = "open", limit: int = 50, offset: int = 0, _: str = admin_api.Admin) -> Dict[str, Any]:
    where = "" if show == "all" else "WHERE f.done = 0"
    with _db().tx() as conn:
        rows = conn.all(f"SELECT f.*, u.name, u.email FROM akzsa_feedback f LEFT JOIN users u ON u.id = f.user_id {where} "
                        "ORDER BY f.created_at DESC LIMIT :l OFFSET :o", {"l": min(200, max(1, limit)), "o": max(0, offset)})
        total = conn.one(f"SELECT COUNT(*) AS n FROM akzsa_feedback f {where}")["n"]
        stars = conn.one("SELECT COUNT(*) AS n, AVG(rating) AS a FROM akzsa_feedback WHERE rating > 0")
    return {"feedback": rows, "total": total, "ratings": stars["n"],
            "average": round(float(stars["a"]), 1) if stars["n"] else None}


@router.post("/v1/admin/feedback/{feedback_id}/done", include_in_schema=False)
def mark_done(feedback_id: str, actor: str = admin_api.Admin) -> Dict[str, Any]:
    with _db().tx() as conn:
        changed = conn.execute("UPDATE akzsa_feedback SET done = 1 WHERE id = :i", {"i": feedback_id})
    if not changed:
        raise AccountError(404, "Not found.")
    admin_api.audit(actor, "feedback.done", feedback_id)
    return {"ok": True}


def purge_user(db: dbmod.Database, user_id: str) -> None:
    """Account deletion removes the person's feedback too."""
    with db.tx() as conn:
        conn.execute(_DDL[0].replace("{INT}", "BIGINT" if db.pg else "INTEGER"))
        conn.execute("DELETE FROM akzsa_feedback WHERE user_id = :u", {"u": user_id})


def install(app) -> None:
    app.include_router(router)
