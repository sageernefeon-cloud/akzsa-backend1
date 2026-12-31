"""The caller's real address behind Render's Cloudflare edge.

X-Forwarded-For keeps whatever the client sent, so its first entry cannot be used for rate limits. Cloudflare
overwrites CF-Connecting-IP with the address it really received the request from. Trusted only on Render.
"""
from __future__ import annotations

import ipaddress
import os


class ClientIp:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and os.getenv("RENDER", "").strip():
            value = dict(scope.get("headers") or []).get(b"cf-connecting-ip", b"").decode("latin-1").strip()
            try:
                ipaddress.ip_address(value)
            except ValueError:
                value = ""
            # No valid header: everyone shares one bucket, never an address the client chose.
            scope = dict(scope, client=(value or "unknown", 0))
        await self.app(scope, receive, send)


class HideTokens:
    """Keeps ?token=... (Google Play notifications) out of the access log."""

    def filter(self, record):
        import re

        if isinstance(record.args, tuple):
            record.args = tuple(re.sub(r"(token=)[^& ]+", r"\1***", a) if isinstance(a, str) else a for a in record.args)
        return True
