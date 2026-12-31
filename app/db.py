"""Tiny database layer. PostgreSQL in production (DATABASE_URL), a local SQLite file in development. No ORM.

SQL is written once, with :name parameters, and sticks to what both databases share: TEXT ids, integer epoch seconds,
ON CONFLICT upserts and plain subqueries. Do not put a literal % in a query (PostgreSQL parameter style).
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional

# {INT} is BIGINT on PostgreSQL (epoch seconds overflow a 32-bit integer in 2038) and INTEGER on SQLite.
_DDL = [
    """CREATE TABLE IF NOT EXISTS users (
        id TEXT PRIMARY KEY,
        email TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL DEFAULT '',
        phone TEXT,
        password_hash TEXT,
        google_sub TEXT UNIQUE,
        created_at {INT} NOT NULL,
        updated_at {INT} NOT NULL,
        last_login_at {INT}
    )""",
    """CREATE TABLE IF NOT EXISTS refresh_tokens (
        token_hash TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        created_at {INT} NOT NULL,
        expires_at {INT} NOT NULL,
        revoked_at {INT}
    )""",
    "CREATE INDEX IF NOT EXISTS refresh_tokens_user_idx ON refresh_tokens (user_id)",
    """CREATE TABLE IF NOT EXISTS reset_codes (
        user_id TEXT PRIMARY KEY,
        code_hash TEXT NOT NULL,
        created_at {INT} NOT NULL,
        expires_at {INT} NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS devices (
        fcm_token TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        platform TEXT NOT NULL DEFAULT 'android',
        created_at {INT} NOT NULL,
        updated_at {INT} NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS devices_user_idx ON devices (user_id)",
]

_PARAM = re.compile(r"(?<![:\w]):([A-Za-z_][A-Za-z0-9_]*)")


class DatabaseNotConfigured(RuntimeError):
    pass


def is_integrity_error(error: BaseException) -> bool:
    """True for a unique/constraint violation from either driver (checked by class name so psycopg stays optional)."""
    return any(cls.__name__ in {"IntegrityError", "UniqueViolation"} for cls in type(error).__mro__)


class Conn:
    """One connection inside a transaction. Rows come back as plain dicts."""

    __slots__ = ("_raw", "_pg")

    def __init__(self, raw: Any, pg: bool):
        self._raw, self._pg = raw, pg

    def _run(self, sql: str, params: Optional[Dict[str, Any]]):
        if self._pg:
            sql = _PARAM.sub(r"%(\1)s", sql)
        return self._raw.execute(sql, params or {})

    def execute(self, sql: str, params: Optional[Dict[str, Any]] = None) -> int:
        return self._run(sql, params).rowcount

    def one(self, sql: str, params: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        row = self._run(sql, params).fetchone()
        return dict(row) if row is not None else None

    def all(self, sql: str, params: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        return [dict(row) for row in self._run(sql, params).fetchall()]


class Database:
    def __init__(self, url: str = "", sqlite_path: str = "akzsa-dev.db"):
        self.pg = url.startswith(("postgres://", "postgresql://"))
        if self.pg:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool

            self._pool = ConnectionPool(
                url,
                min_size=1,
                max_size=max(1, int(os.getenv("AKZSA_DB_POOL_MAX", "5"))),
                kwargs={"row_factory": dict_row},
                check=ConnectionPool.check_connection,  # hosted Postgres (Neon) closes idle connections: test before use
                max_lifetime=1800,
                timeout=10,
                open=True,
            )
        else:
            self._lock = threading.RLock()
            self._sqlite = sqlite3.connect(sqlite_path, check_same_thread=False, isolation_level=None)
            self._sqlite.row_factory = sqlite3.Row
        self._migrate()

    def _migrate(self) -> None:
        int_type = "BIGINT" if self.pg else "INTEGER"
        with self.tx() as conn:
            for statement in _DDL:
                conn.execute(statement.replace("{INT}", int_type))
        # Columns added after the first release (CREATE TABLE IF NOT EXISTS does not touch an existing table).
        self.ensure_column("devices", "app_version", "TEXT")
        self.ensure_column("users", "email_verified_at", int_type)
        with self.tx() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS verify_codes (user_id TEXT PRIMARY KEY, code_hash TEXT NOT NULL, "
                f"created_at {int_type} NOT NULL, expires_at {int_type} NOT NULL, attempts INTEGER NOT NULL DEFAULT 0)"
            )
        self.ensure_column("devices", "last_seen_at", int_type)
        # One account per phone number. If old duplicates exist the index cannot be built yet: keep running (the signup
        # and profile checks still apply) and say so in the log. scripts/fix_duplicate_phones.py clears the duplicates.
        try:
            with self.tx() as conn:
                conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_phone_unique ON users (phone) WHERE phone IS NOT NULL")
        except Exception:
            logging.getLogger("akzsa.db").warning(
                "users_phone_unique was not created because some phone numbers are used twice. Run: python scripts/fix_duplicate_phones.py --apply"
            )

    def ensure_column(self, table: str, column: str, ddl_type: str) -> None:
        """Adds a column if it is missing. Safe to call on every start. Names are code constants, never user input."""
        if not (re.fullmatch(r"[a-z_]+", table) and re.fullmatch(r"[a-z_]+", column) and re.fullmatch(r"[A-Z ]+", ddl_type)):
            raise ValueError("bad column definition")
        try:
            with self.tx() as conn:
                if self.pg:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {ddl_type}")
                else:
                    have = {row["name"] for row in conn.all(f"PRAGMA table_info({table})")}
                    if column not in have:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}")
        except Exception:
            logging.getLogger("akzsa.db").warning("could not add column %s.%s", table, column)

    @contextmanager
    def tx(self) -> Iterator[Conn]:
        """Commits when the block ends normally, rolls back if it raises."""
        if self.pg:
            with self._pool.connection() as raw:
                yield Conn(raw, True)
            return
        with self._lock:
            self._sqlite.execute("BEGIN IMMEDIATE")
            try:
                yield Conn(self._sqlite, False)
            except BaseException:
                self._sqlite.execute("ROLLBACK")
                raise
            else:
                self._sqlite.execute("COMMIT")

    def close(self) -> None:
        if self.pg:
            self._pool.close()
        else:
            self._sqlite.close()


_db: Optional[Database] = None
_db_lock = threading.Lock()


def get_database() -> Database:
    global _db
    if _db is None:
        with _db_lock:
            if _db is None:
                url = os.getenv("DATABASE_URL", "").strip()
                if not url and os.getenv("AKZSA_ENV", "development").strip().lower() == "production":
                    raise DatabaseNotConfigured("DATABASE_URL is required in production.")
                _db = Database(url, os.getenv("AKZSA_SQLITE_PATH", "akzsa-dev.db"))
    return _db


def set_database(database: Optional[Database]) -> None:
    """For tests: swap in an in-memory database (or None to reset)."""
    global _db
    _db = database
