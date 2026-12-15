"""Settings the operator can change from the admin panel without redeploying (prices and daily limits).

Order of precedence for a name such as AKZSA_PRICE_MONTHLY_PAISE:  admin setting (database)  >  environment variable
>  built-in default. Only the names in ALLOWED can be stored, and each has a range, so a typo in the panel can never
make Pro free or the limits absurd. Values are cached for a few seconds per process.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Dict, Optional, Tuple

from app import db as dbmod

logger = logging.getLogger("akzsa.settings")

# name -> (minimum, maximum, label)
ALLOWED: Dict[str, Tuple[int, int, str]] = {
    "AKZSA_PRICE_MONTHLY_PAISE": (100, 10_000_000, "Pro monthly price (paise)"),
    "AKZSA_PRICE_YEARLY_PAISE": (100, 10_000_000, "Pro yearly price (paise)"),
    "AKZSA_FREE_MIC": (0, 86_400, "Free: cloud voice seconds per day"),
    "AKZSA_FREE_TOOLS": (0, 100_000, "Free: AI tools per day"),
    "AKZSA_FREE_CHAT": (0, 100_000, "Free: AI chat messages per day"),
    "AKZSA_FREE_CHARS": (0, 10_000_000, "Free: phonetic typing characters per day"),
    "AKZSA_PRO_MIC": (0, 86_400, "Pro: cloud voice seconds per day"),
    "AKZSA_PRO_MIC_MONTH": (0, 2_700_000, "Pro: cloud voice seconds per month"),
    "AKZSA_PRO_TOOLS": (0, 100_000, "Pro: AI tools per day"),
    "AKZSA_PRO_CHAT": (0, 100_000, "Pro: AI chat messages per day"),
    "AKZSA_PRO_CHARS": (0, 10_000_000, "Pro: phonetic typing characters per day"),
}

_TTL_S = 15.0
_lock = threading.Lock()
_cache: Dict[str, Any] = {"db": None, "at": 0.0, "values": {}}
_ready_for: Optional[object] = None

_DDL = """CREATE TABLE IF NOT EXISTS akzsa_settings (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at {INT} NOT NULL
)"""


def _ensure(database: dbmod.Database) -> None:
    global _ready_for
    if _ready_for is database:
        return
    with database.tx() as conn:
        conn.execute(_DDL.replace("{INT}", "BIGINT" if database.pg else "INTEGER"))
    _ready_for = database


def _overrides() -> Dict[str, int]:
    try:
        database = dbmod.get_database()
    except Exception:
        return {}
    now = time.monotonic()
    with _lock:
        if _cache["db"] is database and now - _cache["at"] < _TTL_S:
            return _cache["values"]
    try:
        _ensure(database)
        with database.tx() as conn:
            rows = conn.all("SELECT name, value FROM akzsa_settings")
    except Exception:
        logger.warning("could not read admin settings; using environment values")
        return {}
    values: Dict[str, int] = {}
    for row in rows:
        try:
            values[row["name"]] = int(row["value"])
        except (TypeError, ValueError):
            continue
    with _lock:
        _cache.update(db=database, at=now, values=values)
    return values


def reset_cache() -> None:
    global _ready_for
    with _lock:
        _cache.update(db=None, at=0.0, values={})
    _ready_for = None


def get_int(name: str, default: int) -> int:
    """Admin override if there is one, else the environment variable, else `default`."""
    if name in ALLOWED:
        override = _overrides().get(name)
        if override is not None:
            return override
    try:
        return int(os.getenv(name, str(default)).strip())
    except ValueError:
        return default


def current(defaults: Dict[str, int]) -> Dict[str, Dict[str, Any]]:
    """Everything the panel can edit: label, range, the value in force and where it comes from."""
    overrides = _overrides()
    out: Dict[str, Dict[str, Any]] = {}
    for name, (low, high, label) in ALLOWED.items():
        source = "admin" if name in overrides else ("env" if os.getenv(name, "").strip() else "default")
        out[name] = {"label": label, "min": low, "max": high, "value": get_int(name, defaults.get(name, low)), "source": source}
    return out


def set_value(database: dbmod.Database, name: str, value: Optional[int]) -> None:
    """Store an override, or remove it (value=None) to fall back to the environment."""
    if name not in ALLOWED:
        raise ValueError("That setting cannot be changed here.")
    low, high, _ = ALLOWED[name]
    _ensure(database)
    with database.tx() as conn:
        if value is None:
            conn.execute("DELETE FROM akzsa_settings WHERE name = :n", {"n": name})
        else:
            if not (low <= int(value) <= high):
                raise ValueError(f"Value must be between {low} and {high}.")
            conn.execute(
                "INSERT INTO akzsa_settings (name, value, updated_at) VALUES (:n, :v, :t) "
                "ON CONFLICT (name) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                {"n": name, "v": str(int(value)), "t": int(time.time())},
            )
    reset_cache()
