"""The operator dashboard page. It holds no data: every call goes to /v1/admin with the admin key."""
import os
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

router = APIRouter(include_in_schema=False)
_DIR = Path(__file__).with_name("admin_static")
_HEADERS = {"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"}
_FILES = {"": "index.html", "admin.js": "admin.js", "admin.css": "admin.css", "config.js": "config.js",
          "logo.png": "logo.png", "mark.svg": "mark.svg"}


def _serve(name: str) -> FileResponse:
    # Same rule as the API: no long admin key on the server means no admin page.
    if len(os.getenv("AKZSA_ADMIN_KEY", "").strip()) < 24 or name not in _FILES:
        raise HTTPException(404, "Not found.")
    return FileResponse(_DIR / _FILES[name], headers=_HEADERS)


@router.get("/admin")
def page() -> FileResponse:
    return _serve("")


@router.get("/admin/{name}")
def asset(name: str) -> FileResponse:
    return _serve(name)
