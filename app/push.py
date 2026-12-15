"""Push notifications through Firebase Cloud Messaging (HTTP v1 API).

Set FIREBASE_SERVICE_ACCOUNT_JSON to the service-account key from Firebase console -> Project settings -> Service accounts
(paste the JSON, or the same JSON base64-encoded if your host dislikes multi-line values).
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import threading
import time
from typing import Any, Dict, Optional

import httpx
import jwt

logger = logging.getLogger("akzsa.push")

_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
_TOKEN_URL = "https://oauth2.googleapis.com/token"


def _load_service_account(raw: str) -> Optional[Dict[str, Any]]:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        info = json.loads(raw if raw.startswith("{") else base64.b64decode(raw).decode("utf-8"))
    except (ValueError, binascii.Error):
        logger.error("FIREBASE_SERVICE_ACCOUNT_JSON is not valid JSON or base64 JSON; push is off")
        return None
    if not all(info.get(k) for k in ("client_email", "private_key", "project_id")):
        logger.error("FIREBASE_SERVICE_ACCOUNT_JSON is missing client_email, private_key or project_id; push is off")
        return None
    return info


class FcmClient:
    def __init__(self, service_account: Optional[Dict[str, Any]]):
        self._sa = service_account
        self._token = ""
        self._token_expires = 0.0
        self._lock = threading.Lock()

    @property
    def configured(self) -> bool:
        return self._sa is not None

    @property
    def project_id(self) -> str:
        return (self._sa or {}).get("project_id", "")

    def _access_token(self) -> str:
        with self._lock:
            now = time.time()
            if self._token and now < self._token_expires - 60:
                return self._token
            assertion = jwt.encode(
                {"iss": self._sa["client_email"], "scope": _SCOPE, "aud": _TOKEN_URL, "iat": int(now), "exp": int(now) + 3600},
                self._sa["private_key"],
                algorithm="RS256",
            )
            response = httpx.post(
                _TOKEN_URL,
                data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
                timeout=10,
            )
            response.raise_for_status()
            body = response.json()
            self._token = body["access_token"]
            self._token_expires = now + int(body.get("expires_in", 3600))
            return self._token

    def send(self, device_token: str, title: str, body: str, data: Optional[Dict[str, Any]] = None, channel: Optional[str] = None) -> str:
        """Returns "ok", "invalid" (token is dead: delete it) or "error" (try again later)."""
        if not self.configured:
            return "error"
        message: Dict[str, Any] = {
            "token": device_token,
            "notification": {"title": title[:100], "body": body[:500]},
            "android": {"priority": "HIGH"},
        }
        if channel:
            message["android"]["notification"] = {"channel_id": channel[:64]}   # the app creates these channels (Account / Offers)
        if data:
            message["data"] = {str(k)[:64]: str(v)[:500] for k, v in list(data.items())[:20]}
        try:
            response = httpx.post(
                f"https://fcm.googleapis.com/v1/projects/{self.project_id}/messages:send",
                json={"message": message},
                headers={"Authorization": f"Bearer {self._access_token()}"},
                timeout=10,
            )
        except (httpx.HTTPError, KeyError) as error:
            logger.warning("FCM request failed: %s", type(error).__name__)
            return "error"
        if response.status_code < 300:
            return "ok"
        reason = response.text.lower()
        if response.status_code == 404 or "unregistered" in reason or "registration token" in reason:
            return "invalid"  # the app was uninstalled or its data cleared; a payload mistake must not delete good devices
        logger.warning("FCM refused a push (HTTP %s)", response.status_code)
        return "error"


_client: Optional[FcmClient] = None


def get_client() -> FcmClient:
    global _client
    if _client is None:
        _client = FcmClient(_load_service_account(os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "")))
    return _client


def set_client(client: Optional[FcmClient]) -> None:
    """For tests."""
    global _client
    _client = client


def notify_user(database: Any, user_id: str, title: str, body: str, data: Optional[Dict[str, Any]] = None, channel: Optional[str] = None) -> Dict[str, int]:
    """Push to every device a person is logged in on. Dead tokens are removed. Returns counts."""
    from app import accounts  # local import: accounts does not depend on push, this just keeps import order simple

    client = get_client()
    tokens = accounts.device_tokens(database, user_id)
    sent, dead = 0, []
    for token in tokens:
        result = client.send(token, title, body, data, channel)
        if result == "ok":
            sent += 1
        elif result == "invalid":
            dead.append(token)
    if dead:
        accounts.drop_devices(database, dead)
    return {"devices": len(tokens), "sent": sent, "removed": len(dead)}


def public_firebase_config() -> Optional[Dict[str, str]]:
    """The app-side Firebase identifiers (public by design; they only work with your app's signature).
    The app fetches them from /v1/auth/config, so the APK needs nothing but the server address."""
    project = os.getenv("FIREBASE_PROJECT_ID", "").strip() or get_client().project_id
    config = {
        "project_id": project,
        "app_id": os.getenv("FIREBASE_APP_ID", "").strip(),
        "api_key": os.getenv("FIREBASE_API_KEY", "").strip(),
        "sender_id": os.getenv("FIREBASE_SENDER_ID", "").strip(),
    }
    return config if all(config.values()) else None
