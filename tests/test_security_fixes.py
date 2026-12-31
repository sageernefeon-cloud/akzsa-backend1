"""Forged addresses and tokens in logs."""
import logging
from unittest import mock

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app import client_ip


def test_forged_forwarded_header_is_ignored_on_render():
    app = FastAPI()

    @app.get("/")
    def who(request: Request):
        return {"ip": request.client.host}

    app.add_middleware(client_ip.ClientIp)
    client = TestClient(app)
    with mock.patch.dict("os.environ", {"RENDER": "true"}):
        forged = {"X-Forwarded-For": "6.6.6.6", "CF-Connecting-IP": "9.9.9.9"}
        assert client.get("/", headers=forged).json()["ip"] == "9.9.9.9"
        assert client.get("/", headers={"X-Forwarded-For": "6.6.6.6"}).json()["ip"] == "unknown"


def test_token_is_hidden_in_access_log():
    record = logging.LogRecord("uvicorn.access", 20, "", 0, "%s %s", ("POST", "/x?token=secret123"), None)
    client_ip.HideTokens().filter(record)
    assert "secret123" not in record.getMessage()
