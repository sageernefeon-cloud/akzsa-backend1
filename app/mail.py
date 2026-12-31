"""Email through Resend (https://resend.com), plus the email designs.

Setup: add your domain in the Resend dashboard (nefeon.site), add the DNS records it shows (SPF + DKIM), then set
RESEND_API_KEY and RESEND_FROM="AKZSA <no-reply@nefeon.site>".
"""
from __future__ import annotations

import html
import logging
import os
import time
from datetime import datetime, timezone
from typing import Tuple

import httpx

logger = logging.getLogger("akzsa.mail")

RESEND_URL = "https://api.resend.com/emails"
DEFAULT_FROM = "AKZSA <no-reply@nefeon.site>"

_FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
_BG, _CARD, _BORDER = "#0B0F14", "#121923", "#1E2A38"
_TEXT, _MUTED, _ACCENT = "#E6EDF3", "#8B98A8", "#2DD4BF"

# Public HTTPS address of the logo. Mail clients fetch it themselves, so it must be reachable without login.
# The backend serves it at /assets/akzsa-logo.png; override with AKZSA_LOGO_URL to host it somewhere else.
DEFAULT_LOGO_URL = "https://api.nefeon.site/assets/akzsa-logo.png"


def _logo_url() -> str:
    return os.getenv("AKZSA_LOGO_URL", "").strip() or DEFAULT_LOGO_URL


def _mask(address: str) -> str:
    name, _, domain = address.partition("@")
    return f"{name[:1]}***@{domain}"


def send_email(to: str, subject: str, html_body: str, text_body: str) -> bool:
    """True when Resend accepted the email. Never raises: a mail problem must not break the request that asked for it."""
    key = os.getenv("RESEND_API_KEY", "").strip()
    if not key:
        logger.warning("RESEND_API_KEY is not set; email to %s was not sent", _mask(to))
        return False
    payload = {
        "from": os.getenv("RESEND_FROM", DEFAULT_FROM).strip() or DEFAULT_FROM,
        "to": [to],
        "subject": subject,
        "html": html_body,
        "text": text_body,
    }
    reply_to = os.getenv("RESEND_REPLY_TO", "").strip()
    if reply_to:
        payload["reply_to"] = reply_to
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    for attempt in (1, 2):
        try:
            response = httpx.post(RESEND_URL, json=payload, headers=headers, timeout=10)
            if response.status_code < 300:
                return True
            if response.status_code < 500 and response.status_code != 429:
                logger.warning("Resend refused the email to %s (HTTP %s)", _mask(to), response.status_code)
                return False
        except httpx.HTTPError as error:
            logger.warning("Resend request failed: %s", type(error).__name__)
        if attempt == 1:
            time.sleep(0.8)
    return False


def _layout(title: str, preheader: str, body_html: str) -> str:
    """One dark card on a dark page. Table layout and inline styles, so it looks right in Gmail, Outlook and Apple Mail."""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark light"><meta name="supported-color-schemes" content="dark light">
<title>{html.escape(title)}</title></head>
<body style="margin:0;padding:0;background:{_BG};">
<div style="display:none;max-height:0;overflow:hidden;opacity:0;color:{_BG};">{html.escape(preheader)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="{_BG}" style="background:{_BG};">
<tr><td align="center" style="padding:32px 16px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:520px;">
<tr><td align="center" style="padding:0 4px 20px;font-family:{_FONT};">
<img src="{html.escape(_logo_url(), quote=True)}" alt="AKZSA" width="64" height="64"
 style="display:block;margin:0 auto 10px;width:64px;height:64px;border:0;border-radius:16px;outline:none;text-decoration:none;">
<span style="font-size:18px;font-weight:700;letter-spacing:1.5px;color:{_TEXT};">AKZSA</span></td></tr>
<tr><td bgcolor="{_CARD}" style="background:{_CARD};border:1px solid {_BORDER};border-radius:16px;padding:32px 28px;font-family:{_FONT};color:{_TEXT};">
{body_html}
</td></tr>
<tr><td style="padding:20px 8px 0;font-family:{_FONT};font-size:12px;line-height:18px;color:{_MUTED};text-align:center;">
AKZSA keyboard &middot; Powered by NEFEON<br>You got this email because of an action on your AKZSA account.</td></tr>
</table></td></tr></table></body></html>"""


def _greeting(name: str) -> str:
    first = (name or "").split(" ")[0]
    return f"Hi {first}," if first else "Hi there,"


def reset_code_email(name: str, code: str, minutes: int = 15) -> Tuple[str, str, str]:
    """Returns (subject, html, text). The code is not in the subject, so it never shows on a lock screen."""
    greeting = html.escape(_greeting(name))
    body = f"""
<h1 style="margin:0 0 12px;font-size:22px;line-height:28px;font-weight:700;color:{_TEXT};">Reset your password</h1>
<p style="margin:0 0 22px;font-size:15px;line-height:23px;color:{_MUTED};">{greeting} use this code in the AKZSA app to choose a new password.</p>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center" bgcolor="{_BG}"
 style="background:{_BG};border:1px solid {_BORDER};border-radius:12px;padding:20px 8px;font-family:'SF Mono',Menlo,Consolas,'Courier New',monospace;font-size:36px;font-weight:700;letter-spacing:10px;color:{_ACCENT};">{html.escape(code)}</td></tr></table>
<p style="margin:22px 0 0;font-size:14px;line-height:22px;color:{_MUTED};">It works for <strong style="color:{_TEXT};">{minutes} minutes</strong> and only once.
If you did not ask for this, you can ignore this email. Your password stays the same, and nobody can use the code without access to this inbox.</p>"""
    text = (
        f"{_greeting(name)}\n\nYour AKZSA password reset code is {code}.\n"
        f"It works for {minutes} minutes. If you did not ask for this, ignore this email; your password stays the same.\n\n"
        "AKZSA keyboard - Powered by NEFEON\n"
    )
    return "Your AKZSA password reset code", _layout("Reset your password", f"Your code is valid for {minutes} minutes.", body), text


def verify_code_email(name: str, code: str, minutes: int = 15) -> Tuple[str, str, str]:
    """Returns (subject, html, text). Same layout as the reset email."""
    _, page, text = reset_code_email(name, code, minutes)
    for old, new in (("Reset your password", "Verify your email"), ("to choose a new password", "to verify your email"),
                     ("password reset code", "verification code"),
                     ("Your password stays the same, and nobody", "Nobody"), ("; your password stays the same", "")):
        page, text = page.replace(old, new), text.replace(old, new)
    return "Your AKZSA verification code", page, text


def password_changed_email(name: str) -> Tuple[str, str, str]:
    greeting = html.escape(_greeting(name))
    when = datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    support = os.getenv("AKZSA_SUPPORT_EMAIL", "").strip()
    help_line = f" Or write to {html.escape(support)}." if support else ""
    body = f"""
<h1 style="margin:0 0 12px;font-size:22px;line-height:28px;font-weight:700;color:{_TEXT};">Your password was changed</h1>
<p style="margin:0 0 16px;font-size:15px;line-height:23px;color:{_MUTED};">{greeting} the password for your AKZSA account was changed on {html.escape(when)}.
You were signed out on all devices, so log in again with the new password.</p>
<p style="margin:0;font-size:14px;line-height:22px;color:{_MUTED};"><strong style="color:{_TEXT};">Was this not you?</strong>
Use Forgot password in the app right away to take your account back.{help_line}</p>"""
    text = (
        f"{_greeting(name)}\n\nThe password for your AKZSA account was changed on {when}. "
        "You were signed out on all devices.\n\nWas this not you? Use Forgot password in the app right away"
        + (f", or write to {support}" if support else "")
        + ".\n\nAKZSA keyboard - Powered by NEFEON\n"
    )
    return "Your AKZSA password was changed", _layout("Password changed", "Your password was just changed.", body), text
