"""Several API keys per provider, rotated automatically.

Put comma-separated keys in the usual variable, e.g. GROQ_API_KEY=key1,key2,key3. The app code keeps using the
first key; when a request carrying it goes out through httpx, this module checks every key first (resting, requests
and tokens left), sends with the healthiest, least recently used one and retries with another if it is rejected.
Resting keys are saved in the database (as hashes), so a restart does not forget them. Keys are never logged.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time

import httpx

log = logging.getLogger("akzsa.keys")
SWITCH = {401: 3600, 402: 3600, 403: 600, 429: 60, 432: 3600, 433: 3600}  # status -> rest in seconds


KEY_WIDE = {401, 402, 403, 432, 433}  # the whole key is bad, not only one model
UNITS = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _duration(value) -> float:
    """'2m59.56s', '7.66s' or '120ms' -> seconds."""
    return sum(float(n) * UNITS[u] for n, u in re.findall(r"([\d.]+)(ms|h|m|s)", value or ""))


class Pool:
    def __init__(self, name: str, keys: list[str]):
        self.name, self.keys = name, keys
        self.rpm = int(_number(os.getenv(f"AKZSA_{name.upper()}_RPM")) or 0)  # per key; 0 = no own limit
        self.ids = {k: hashlib.sha256(k.encode()).hexdigest()[:16] for k in keys}
        self.until: dict = {}  # (key id, scope) -> wall-clock time; scope "*" = every model
        self.left: dict = {}  # (key id, scope) -> {"requests"/"tokens": [left, limit, resets at]}
        self.sent: dict = {k: [] for k in keys}
        self.used = {k: 0.0 for k in keys}
        self.loaded = False

    def wait(self, key: str, scope: str, tokens: int = 0) -> float:
        """Seconds until this key can take a request of this size (0 = now)."""
        now, kid = time.time(), self.ids[key]
        ready = max(self.until.get((kid, "*"), 0), self.until.get((kid, scope), 0))
        for kind, (left, _, resets) in self.left.get((kid, scope), {}).items():
            if resets > now and left < (tokens if kind == "tokens" else 1):
                ready = max(ready, resets)
        self.sent[key] = [t for t in self.sent[key] if t > now - 60]
        if self.rpm and len(self.sent[key]) >= self.rpm:
            ready = max(ready, self.sent[key][-self.rpm] + 60)
        return max(0.0, ready - now)

    def low(self, key: str, scope: str) -> bool:
        """Under 10% left of anything the provider reports, or of our own per-minute limit."""
        now = time.time()
        rows = self.left.get((self.ids[key], scope), {}).values()
        if any(resets > now and limit and left < limit * 0.1 for left, limit, resets in rows):
            return True
        return bool(self.rpm) and len([t for t in self.sent[key] if t > now - 60]) >= self.rpm * 0.9

    def order(self, scope: str = "", tokens: int = 0) -> list[str]:
        """Keys that fit now: healthy before nearly empty, then least recently used. Else the soonest one."""
        waits = {k: self.wait(k, scope, tokens) for k in self.keys}
        ready = [k for k in self.keys if not waits[k]]
        ready.sort(key=lambda k: (self.low(k, scope), self.used[k]))
        return ready or [min(self.keys, key=waits.__getitem__)]

    def take(self, key: str, scope: str, tokens: int) -> None:
        """Books the request before it is sent, so parallel requests do not all count the same room."""
        now = time.time()
        self.used[key] = time.monotonic_ns()
        self.sent[key].append(now)
        for kind, row in self.left.get((self.ids[key], scope), {}).items():
            row[0] -= tokens if kind == "tokens" else 1

    def learn(self, key: str, scope: str, headers) -> None:
        for kind in ("requests", "tokens"):
            left = _number(headers.get(f"x-ratelimit-remaining-{kind}"))
            if left is not None:
                limit = _number(headers.get(f"x-ratelimit-limit-{kind}")) or 0
                resets = time.time() + (_duration(headers.get(f"x-ratelimit-reset-{kind}")) or 60)
                self.left.setdefault((self.ids[key], scope), {})[kind] = [left, limit, resets]

    async def rest(self, key: str, status: int, headers, scope: str = "") -> None:
        seconds = SWITCH[status]
        seconds = max(1.0, _number(headers.get("retry-after")) or seconds)
        slot = (self.ids[key], "*" if status in KEY_WIDE else scope)
        self.until[slot] = time.time() + seconds
        log.warning("%s key #%d resting %.0fs (HTTP %d)", self.name, self.keys.index(key) + 1, seconds, status)
        await asyncio.to_thread(_save, slot, self.until[slot])

    async def load(self) -> None:
        if not self.loaded:
            self.loaded = True
            ids = set(self.ids.values())
            for kid, scope, until in await asyncio.to_thread(_saved):
                if kid in ids:
                    self.until[(kid, scope)] = until


_TABLE = "CREATE TABLE IF NOT EXISTS akzsa_keystate (kid TEXT, scope TEXT, until_at INTEGER, PRIMARY KEY (kid, scope))"


def _save(slot, until: float) -> None:
    try:
        from app import db

        with db.get_database().tx() as conn:
            conn.execute(_TABLE)
            conn.execute("INSERT INTO akzsa_keystate (kid, scope, until_at) VALUES (:k, :s, :u) "
                         "ON CONFLICT (kid, scope) DO UPDATE SET until_at = excluded.until_at",
                         {"k": slot[0], "s": slot[1], "u": int(until) + 1})
    except Exception:
        log.warning("could not save key state")


def _saved() -> list:
    try:
        from app import db

        with db.get_database().tx() as conn:
            conn.execute(_TABLE)
            rows = conn.all("SELECT * FROM akzsa_keystate WHERE until_at > :n", {"n": int(time.time())})
            return [(r["kid"], r["scope"], r["until_at"]) for r in rows]
    except Exception:
        return []


_pools: dict[str, Pool] = {}  # first key -> pool


def register(name: str, raw: str) -> str:
    """Parses 'k1,k2,...' and returns the first key (or '')."""
    keys = list(dict.fromkeys(k.strip() for k in raw.split(",") if k.strip()))
    if keys:
        _pools[keys[0]] = Pool(name, keys)
    return keys[0] if keys else ""


async def connect(first: str, open_with):
    """For the live dictation socket: tries each key until the provider accepts the connection."""
    pool = _pools.get(first)
    if pool is None:
        return await open_with(first)
    await pool.load()
    keys = pool.order("live")
    for index, key in enumerate(keys):
        pool.take(key, "live", 0)
        try:
            return await open_with(key)
        except Exception as error:
            response = getattr(error, "response", None)
            status = getattr(response, "status_code", None) or getattr(error, "status_code", None)
            if status not in SWITCH:
                raise
            await pool.rest(key, status, getattr(response, "headers", None) or {}, "live")
            if index == len(keys) - 1:
                raise


def status() -> list:
    """For the admin page. Shows key numbers, never the keys."""
    out = []
    for pool in _pools.values():
        for number, key in enumerate(pool.keys, 1):
            kid = pool.ids[key]
            scopes = {s for k, s in [*pool.until, *pool.left] if k == kid} or {"*"}
            for scope in sorted(scopes):
                wait = pool.wait(key, scope)
                out.append({"provider": pool.name, "key": number, "scope": scope,
                            "state": "resting" if wait else "low" if pool.low(key, scope) else "ok",
                            "ready_in_s": int(wait), "last_minute": len(pool.sent[key]),
                            "left": {kind: int(row[0]) for kind, row in pool.left.get((kid, scope), {}).items()
                                     if row[2] > time.time()}})
    return out


def _cost(request: httpx.Request) -> tuple[str, int]:
    """(scope, rough tokens): limits differ per model, and a chat call costs about 4 bytes per token plus the answer."""
    scope, tokens = request.url.path, 0
    if request.headers.get("content-type", "").startswith("application/json"):
        try:
            data = json.loads(request.content)
            if "messages" in data:
                scope = str(data.get("model", scope))
                tokens = len(request.content) // 4 + int(data.get("max_completion_tokens") or data.get("max_tokens") or 0)
        except (ValueError, TypeError):
            pass
    return scope, tokens


def _find(request: httpx.Request):
    for first, pool in _pools.items():
        for header, prefix in (("authorization", "Bearer "), ("api-subscription-key", "")):
            if request.headers.get(header) == prefix + first:
                return pool, lambda k, h=header, p=prefix: request.headers.__setitem__(h, p + k)
        if request.url.params.get("api_key") == first:
            return pool, lambda k: setattr(request, "url", request.url.copy_set_param("api_key", k))
    return None, None


_original_send = httpx.AsyncClient.send


async def _send(client, request, **kwargs):
    pool, use = _find(request)
    if pool is None:
        return await _original_send(client, request, **kwargs)
    await request.aread()  # makes uploads (audio) replayable
    await pool.load()
    scope, tokens = _cost(request)
    keys = pool.order(scope, tokens)
    for index, key in enumerate(keys):
        use(key)
        pool.take(key, scope, tokens)
        response = await _original_send(client, request, **kwargs)
        pool.learn(key, scope, response.headers)
        if response.status_code not in SWITCH:
            return response
        await pool.rest(key, response.status_code, response.headers, scope)
        if index < len(keys) - 1:
            await response.aclose()
    return response


httpx.AsyncClient.send = _send
