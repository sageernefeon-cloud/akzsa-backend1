"""Free / Pro limits, the failed-calls-are-free rule, Razorpay checkout, webhook security and the admin plan route."""
import hashlib
import hmac
import io
import json
import os
import sys
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

import app.main as main
from app import auth_routes, billing, mail, push, quota, security
from app import db as dbmod
from app.db import Database

SECRET = "x" * 48
ADMIN_KEY = "k" * 30
WEBHOOK_SECRET = "whsec_test_secret_value"


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code, self._payload = status_code, payload

    def json(self):
        return self._payload


class FakeAsyncClient:
    responses = []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, **kwargs):
        return self.responses.pop(0)


def groq_json(text):
    return FakeResponse(200, {"choices": [{"message": {"content": json.dumps({"text": text})}}]})


def wav_bytes(seconds):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x01\x02" * 16000 * seconds)
    return buf.getvalue()


class Base(unittest.TestCase):
    ENV = {}

    def setUp(self):
        env = {
            "AKZSA_TRIAL_DAYS": "0", "AKZSA_JWT_SECRET": SECRET, "GOOGLE_WEB_CLIENT_ID": "web-id.apps.googleusercontent.com", "AKZSA_ADMIN_KEY": ADMIN_KEY,
            "RESEND_API_KEY": "", "FIREBASE_APP_ID": "", "RAZORPAY_KEY_ID": "rzp_test_abc", "RAZORPAY_KEY_SECRET": "secret_abc",
            "RAZORPAY_WEBHOOK_SECRET": WEBHOOK_SECRET, "AKZSA_PUBLIC_URL": "https://api.example.test",
            "AKZSA_FREE_TOOLS": "3", "AKZSA_FREE_CHAT": "2", "AKZSA_FREE_MIC": "10", "AKZSA_FREE_CHARS": "10",
        }
        env.update(self.ENV)
        self.patches = [patch.dict(os.environ, env), patch.object(security, "_SCRYPT_N", 2 ** 10), patch.object(main, "SERVER_TOKEN", "")]
        for p in self.patches:
            p.start()
        self.database = Database(sqlite_path=":memory:")
        dbmod.set_database(self.database)
        quota._schema_for = None
        quota._clock = time.time
        auth_routes.reset_limiters()
        billing.CHECKOUT_LIMITER.reset()
        self.mail = patch.object(mail, "send_email", return_value=True)
        self.mail.start()
        self.client = TestClient(main.app)
        FakeAsyncClient.responses = []

    def tearDown(self):
        quota._clock = time.time
        quota._schema_for = None
        self.mail.stop()
        dbmod.set_database(None)
        self.database.close()
        push.set_client(None)
        for p in reversed(self.patches):
            p.stop()

    def signup(self, email="asha@example.com", phone="9876543210"):
        r = self.client.post("/v1/auth/signup", json={"email": email, "password": "correct-horse-9", "name": "Asha Rao", "phone": phone})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        return {"Authorization": f"Bearer {data['access_token']}"}, data["user"]["id"]


class TimeAndCountingTests(Base):
    def test_day_rolls_over_at_midnight_india_time(self):
        # 2026-01-01 18:29:59 UTC = 23:59:59 IST, one second later it is the next India day
        import calendar
        base = calendar.timegm((2026, 1, 1, 18, 29, 59))
        self.assertEqual(quota.day_key(base), "2026-01-01")
        self.assertEqual(quota.day_key(base + 1), "2026-01-02")
        self.assertEqual(quota.next_reset(base), base + 1)

    def test_charge_stops_at_the_limit_and_refund_gives_it_back(self):
        _, uid = self.signup()
        self.assertTrue(quota.try_charge(uid, "tools", 2)[0])
        ok, used, limit, plan = quota.try_charge(uid, "tools", 2)
        self.assertFalse(ok)
        self.assertEqual((used, limit, plan), (2, 3, "free"))
        self.assertTrue(quota.try_charge(uid, "tools", 1)[0])
        quota.refund(uid, "tools", 3, quota.day_key())
        self.assertEqual(quota.snapshot(uid)["used"]["tools"], 0)

    def test_pro_has_bigger_limits_and_expires(self):
        _, uid = self.signup()
        now = int(time.time())
        quota.grant_pro(uid, 30, now)
        self.assertEqual(quota.snapshot(uid, now)["plan"], "pro")
        self.assertEqual(quota.snapshot(uid, now)["limits"]["tools"], 150)
        self.assertEqual(quota.snapshot(uid, now + 31 * 86400)["plan"], "free")

    def test_mic_never_goes_above_the_daily_limit(self):
        _, uid = self.signup()
        quota.add_mic_seconds(uid, 500)
        self.assertEqual(quota.snapshot(uid)["used"]["mic"], 10)
        self.assertEqual(quota.mic_remaining(uid), 0)
        self.assertIsNone(quota.mic_remaining(""))


class ToolRouteTests(Base):
    def test_translate_costs_three_and_the_limit_answers_429_with_details(self):
        headers, uid = self.signup()
        main.GROQ_API_KEY = "k"
        FakeAsyncClient.responses = [groq_json("Namaste")]
        with patch.object(main.httpx, "AsyncClient", FakeAsyncClient):
            r = self.client.post("/v1/ai/transform", headers=headers, json={"task": "translate", "text": "hello", "language": "Hindi"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(quota.snapshot(uid)["used"]["tools"], 3)
        r = self.client.post("/v1/ai/transform", headers=headers, json={"task": "rewrite", "text": "hello"})
        self.assertEqual(r.status_code, 429)
        body = r.json()
        self.assertEqual((body["code"], body["kind"], body["limit"], body["used"], body["plan"]), ("quota_exceeded", "tools", 3, 3, "free"))
        self.assertIn("midnight", body["detail"])
        self.assertGreater(body["resets_at"], int(time.time()))
        self.assertIn("Retry-After", r.headers)

    def test_a_failed_call_costs_nothing(self):
        headers, uid = self.signup()
        main.GROQ_API_KEY = ""                      # the route answers 503
        r = self.client.post("/v1/ai/transform", headers=headers, json={"task": "rewrite", "text": "hello"})
        self.assertEqual(r.status_code, 503)
        self.assertEqual(quota.snapshot(uid)["used"]["tools"], 0)

    def test_a_good_call_is_counted_and_usage_route_shows_it(self):
        headers, uid = self.signup()
        main.GROQ_API_KEY = "k"
        FakeAsyncClient.responses = [groq_json("Hello.")]
        with patch.object(main.httpx, "AsyncClient", FakeAsyncClient):
            r = self.client.post("/v1/ai/transform", headers=headers, json={"task": "rewrite", "text": "hello"})
        self.assertEqual(r.status_code, 200, r.text)
        usage = self.client.get("/v1/usage", headers=headers).json()
        self.assertEqual((usage["plan"], usage["used"]["tools"], usage["limits"]["tools"]), ("free", 1, 3))
        self.assertIn("monthly", usage["prices"])
        self.assertTrue(usage["payments_available"])
        self.assertEqual(self.client.get("/v1/usage").status_code, 401)

    def test_people_cannot_share_or_reset_each_other(self):
        h1, _ = self.signup("a@example.com", "9876543210")
        h2, _ = self.signup("b@example.com", "9123456780")
        main.GROQ_API_KEY = "k"
        for _ in range(3):
            FakeAsyncClient.responses = [groq_json("x")]
            with patch.object(main.httpx, "AsyncClient", FakeAsyncClient):
                self.assertEqual(self.client.post("/v1/ai/transform", headers=h1, json={"task": "rewrite", "text": "hi"}).status_code, 200)
        self.assertEqual(self.client.post("/v1/ai/transform", headers=h1, json={"task": "rewrite", "text": "hi"}).status_code, 429)
        FakeAsyncClient.responses = [groq_json("x")]
        with patch.object(main.httpx, "AsyncClient", FakeAsyncClient):
            self.assertEqual(self.client.post("/v1/ai/transform", headers=h2, json={"task": "rewrite", "text": "hi"}).status_code, 200)

    def test_a_fake_install_id_does_not_give_a_fresh_allowance(self):
        headers, _ = self.signup()
        main.GROQ_API_KEY = "k"
        for i in range(3):
            FakeAsyncClient.responses = [groq_json("x")]
            with patch.object(main.httpx, "AsyncClient", FakeAsyncClient):
                self.client.post("/v1/ai/transform", headers={**headers, "X-AKZSA-Install-Id": f"00000000-0000-4000-8000-00000000000{i}"}, json={"task": "rewrite", "text": "hi"})
        r = self.client.post("/v1/ai/transform", headers={**headers, "X-AKZSA-Install-Id": "00000000-0000-4000-8000-0000000000ff"}, json={"task": "rewrite", "text": "hi"})
        self.assertEqual(r.status_code, 429)


class ChatTests(Base):
    def chat(self, headers, web=False):
        FakeAsyncClient.responses = [FakeResponse(200, {"choices": [{"message": {"content": "Sure, here you go."}}]})]
        with patch.object(main.httpx, "AsyncClient", FakeAsyncClient):
            return self.client.post("/v1/ai/chat", headers=headers, json={"messages": [{"role": "user", "content": "tell me a joke"}], "web_search": web})

    def test_chat_limit_and_helpers_are_blocked_when_empty(self):
        headers, _ = self.signup()
        main.GROQ_API_KEY = "k"
        self.assertEqual(self.chat(headers).status_code, 200)
        self.assertEqual(self.chat(headers).status_code, 200)
        r = self.chat(headers)
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.json()["kind"], "chat")
        helper = self.client.post("/v1/ai/chat/decide", headers=headers, json={"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(helper.status_code, 429)

    def test_web_search_is_a_pro_feature(self):
        headers, uid = self.signup()
        main.GROQ_API_KEY = "k"
        main.TAVILY_API_KEY = "t"
        r = self.chat(headers, web=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["searched"])
        self.assertIn("Pro", r.json()["search_note"])
        quota.grant_pro(uid, 30)
        self.assertTrue(self.client.post("/v1/ai/chat/decide", headers=headers, json={"messages": [{"role": "user", "content": "hi"}], "web_search": False}).status_code == 200)


class VoiceTests(Base):
    def transcribe(self, headers, seconds):
        FakeAsyncClient.responses = [FakeResponse(200, {"text": "hello there my friend"}), FakeResponse(200, {"choices": [{"message": {"content": '{"text":"Hello there, my friend."}'}}]})]
        with patch.object(main.httpx, "AsyncClient", FakeAsyncClient):
            return self.client.post("/v1/voice/transcribe", headers={**headers, "Content-Type": "audio/wav"}, content=wav_bytes(seconds))

    def test_voice_seconds_are_counted_then_blocked(self):
        headers, uid = self.signup()
        main.GROQ_API_KEY = "k"
        r = self.transcribe(headers, 4)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(quota.snapshot(uid)["used"]["mic"], 4)
        self.assertEqual(self.transcribe(headers, 8).status_code, 200)            # 4 s were left: allowed, then capped at 10
        self.assertEqual(quota.snapshot(uid)["used"]["mic"], 10)
        r = self.transcribe(headers, 2)
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.json()["kind"], "mic")

    def test_live_dictation_is_refused_when_the_time_is_used_up(self):
        headers, uid = self.signup()
        main.SARVAM_API_KEY = "s"
        quota.add_mic_seconds(uid, 10)
        with self.client.websocket_connect("/v1/voice/stream", headers={**headers, "X-AKZSA-Language": "en"}) as ws:
            message = json.loads(ws.receive_text())
        self.assertEqual(message["type"], "error")
        self.assertTrue(message["fatal"])
        self.assertIn("voice", message["message"].lower())


class PhoneticTypingTests(Base):
    def test_only_new_words_are_charged(self):
        headers, uid = self.signup()
        main.SARVAM_API_KEY = "s"
        reply = FakeResponse(200, {"transliterated_text": "\u0928\u092e\u0938\u094d\u0924\u0947"})
        FakeAsyncClient.responses = [reply]
        with patch.object(main.httpx, "AsyncClient", FakeAsyncClient), patch.object(main.translit, "parse_response", return_value="\u0928\u092e\u0938\u094d\u0924\u0947"):
            a = self.client.post("/v1/typing/transliterate", headers=headers, json={"text": "namaste", "language": "hi-IN"})
            b = self.client.post("/v1/typing/transliterate", headers=headers, json={"text": "namaste", "language": "hi-IN"})
        self.assertEqual((a.status_code, b.status_code), (200, 200))
        self.assertTrue(b.json()["cached"])
        self.assertEqual(quota.snapshot(uid)["used"]["chars"], 7)


class BillingTests(Base):
    LINK = {"id": "plink_ABC123", "short_url": "https://rzp.io/i/abc123"}

    def sign(self, body: bytes, secret=WEBHOOK_SECRET):
        return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    def event(self, link_id="plink_ABC123", ref="", amount=19900, currency="INR", pay_status="captured", link_status="paid", pay_id="pay_X1"):
        return json.dumps({"entity": "event", "event": "payment_link.paid", "payload": {
            "payment_link": {"entity": {"id": link_id, "reference_id": ref, "status": link_status, "amount": amount}},
            "payment": {"entity": {"id": pay_id, "status": pay_status, "amount": amount, "currency": currency}}}}).encode()

    def checkout(self, headers, plan="monthly"):
        async def fake_post(path, payload):
            self.last_payload = payload
            link = dict(self.LINK)
            if getattr(self, "unique_links", False):
                link["id"] = "plink_" + payload["reference_id"][:12]
            return link
        with patch.object(billing, "_rzp_post", fake_post):
            return self.client.post("/v1/billing/checkout", headers=headers, json={"plan": plan})

    def confirm_ok(self, amount=19900):
        async def fake_get(path):
            return {"status": "captured", "amount": amount, "currency": "INR"}
        return patch.object(billing, "_rzp_get", fake_get)

    def post_webhook(self, body, signature=None):
        return self.client.post("/v1/billing/webhook", content=body, headers={"X-Razorpay-Signature": signature if signature is not None else self.sign(body)})

    def test_checkout_uses_the_server_price_and_needs_login(self):
        headers, uid = self.signup()
        self.assertEqual(self.client.post("/v1/billing/checkout", json={"plan": "monthly"}).status_code, 401)
        r = self.client.post("/v1/billing/checkout", headers=headers, json={"plan": "forever"})
        self.assertEqual(r.status_code, 422)
        r = self.checkout(headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["url"], "https://rzp.io/i/abc123")
        self.assertEqual(self.last_payload["amount"], 19900)
        self.assertEqual(self.last_payload["currency"], "INR")
        self.assertEqual(self.last_payload["callback_url"], "https://api.example.test/v1/billing/return")
        # the app cannot send its own price
        async def fake_post(path, payload):
            self.last_payload = payload
            return dict(self.LINK)
        with patch.object(billing, "_rzp_post", fake_post):
            self.client.post("/v1/billing/checkout", headers=headers, json={"plan": "yearly", "amount_paise": 100})
        self.assertEqual(self.last_payload["amount"], 149900)

    def test_checkout_refuses_a_strange_payment_link(self):
        headers, _ = self.signup()
        async def evil(path, payload):
            return {"id": "plink_1", "short_url": "https://evil.example.com/pay"}
        with patch.object(billing, "_rzp_post", evil):
            r = self.client.post("/v1/billing/checkout", headers=headers, json={"plan": "monthly"})
        self.assertEqual(r.status_code, 502)

    def test_checkout_is_off_without_razorpay_keys(self):
        headers, _ = self.signup()
        with patch.dict(os.environ, {"RAZORPAY_KEY_ID": "", "RAZORPAY_KEY_SECRET": ""}):
            self.assertEqual(self.client.post("/v1/billing/checkout", headers=headers, json={"plan": "monthly"}).status_code, 503)

    def test_checkout_is_rate_limited(self):
        headers, _ = self.signup()
        self.unique_links = True
        codes = [self.checkout(headers).status_code for _ in range(7)]
        self.assertEqual(codes[:5], [200] * 5)
        self.assertEqual(codes[5], 429)

    def test_webhook_activates_pro_once(self):
        headers, uid = self.signup()
        ref = self.checkout(headers).json()["ref"]
        body = self.event(ref=ref)
        with self.confirm_ok():
            first = self.post_webhook(body)
            second = self.post_webhook(body)
        self.assertEqual(first.json()["result"], "activated")
        self.assertEqual(second.json()["result"], "duplicate")
        snap = quota.snapshot(uid)
        self.assertEqual(snap["plan"], "pro")
        self.assertAlmostEqual(snap["expires_at"], time.time() + 30 * 86400, delta=60)
        self.assertEqual(self.client.get("/v1/usage", headers=headers).json()["plan"], "pro")

    def test_paying_again_adds_time_after_the_old_time(self):
        headers, uid = self.signup()
        ref = self.checkout(headers).json()["ref"]
        with self.confirm_ok():
            self.post_webhook(self.event(ref=ref, pay_id="pay_A"))
        first_expiry = quota.snapshot(uid)["expires_at"]
        self.LINK = {"id": "plink_SECOND", "short_url": "https://rzp.io/i/second"}
        ref2 = self.checkout(headers, "yearly").json()["ref"]
        with self.confirm_ok(149900):
            self.post_webhook(self.event(link_id="plink_SECOND", ref=ref2, amount=149900, pay_id="pay_B"))
        self.assertEqual(quota.snapshot(uid)["expires_at"], first_expiry + 365 * 86400)

    def test_webhook_rejects_bad_or_missing_signatures(self):
        headers, uid = self.signup()
        ref = self.checkout(headers).json()["ref"]
        body = self.event(ref=ref)
        self.assertEqual(self.post_webhook(body, signature="0" * 64).status_code, 400)
        self.assertEqual(self.post_webhook(body, signature=self.sign(body, "wrong-secret")).status_code, 400)
        self.assertEqual(self.client.post("/v1/billing/webhook", content=body).status_code, 400)
        with patch.dict(os.environ, {"RAZORPAY_WEBHOOK_SECRET": ""}):
            self.assertEqual(self.post_webhook(body, signature=self.sign(body, "")).status_code, 400)
        self.assertEqual(quota.snapshot(uid)["plan"], "free")

    def test_webhook_checks_amount_currency_status_and_link(self):
        headers, uid = self.signup()
        ref = self.checkout(headers).json()["ref"]
        with self.confirm_ok(100):
            self.assertEqual(self.post_webhook(self.event(ref=ref, amount=100)).json()["result"], "mismatch")
        with self.confirm_ok():
            self.assertEqual(self.post_webhook(self.event(ref=ref, currency="USD")).json().get("ignored"), "not confirmed")
            self.assertEqual(self.post_webhook(self.event(ref=ref, pay_status="failed")).json().get("ignored"), "not captured")
            self.assertEqual(self.post_webhook(self.event(link_id="plink_UNKNOWN", ref="nope")).json()["result"], "unknown")
            self.assertEqual(self.post_webhook(self.event(ref="someone-elses-ref")).json()["result"], "unknown")
        self.assertEqual(quota.snapshot(uid)["plan"], "free")

    def test_webhook_needs_razorpay_to_confirm_the_payment(self):
        headers, uid = self.signup()
        ref = self.checkout(headers).json()["ref"]
        async def says_failed(path):
            return {"status": "failed", "amount": 19900, "currency": "INR"}
        with patch.object(billing, "_rzp_get", says_failed):
            self.assertEqual(self.post_webhook(self.event(ref=ref)).json().get("ignored"), "not confirmed")
        async def down(path):
            raise billing.ProviderError("network")
        with patch.object(billing, "_rzp_get", down):
            self.assertEqual(self.post_webhook(self.event(ref=ref)).status_code, 503)       # Razorpay will retry
        self.assertEqual(quota.snapshot(uid)["plan"], "free")

    def test_other_events_are_ignored_politely(self):
        body = json.dumps({"event": "payment.failed", "payload": {}}).encode()
        self.assertEqual(self.post_webhook(body).status_code, 200)

    def test_return_page_never_grants_pro(self):
        headers, uid = self.signup()
        r = self.client.get("/v1/billing/return?razorpay_payment_link_status=paid&razorpay_payment_id=pay_1")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Thank you", r.text)
        self.assertEqual(quota.snapshot(uid)["plan"], "free")


class AdminAndDeleteTests(Base):
    def test_admin_grants_and_revokes_pro(self):
        headers, uid = self.signup()
        self.assertEqual(self.client.post("/v1/admin/plan", json={"email": "asha@example.com"}).status_code, 401)
        self.assertEqual(self.client.post("/v1/admin/plan", headers={"X-Admin-Key": "wrong" * 8}, json={"email": "asha@example.com"}).status_code, 401)
        r = self.client.post("/v1/admin/plan", headers={"X-Admin-Key": ADMIN_KEY}, json={"email": "ASHA@example.com", "days": 10})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(quota.snapshot(uid)["plan"], "pro")
        self.client.post("/v1/admin/plan", headers={"X-Admin-Key": ADMIN_KEY}, json={"email": "asha@example.com", "plan": "free"})
        self.assertEqual(quota.snapshot(uid)["plan"], "free")
        self.assertEqual(self.client.post("/v1/admin/plan", headers={"X-Admin-Key": ADMIN_KEY}, json={"email": "nobody@example.com"}).status_code, 404)

    def test_admin_route_is_hidden_without_a_long_key(self):
        with patch.dict(os.environ, {"AKZSA_ADMIN_KEY": "short"}):
            self.assertEqual(self.client.post("/v1/admin/plan", headers={"X-Admin-Key": "short"}, json={"email": "a@b.co"}).status_code, 404)

    def test_deleting_the_account_removes_usage_and_plan(self):
        headers, uid = self.signup()
        quota.grant_pro(uid, 30)
        quota.try_charge(uid, "tools", 1)
        self.assertEqual(self.client.delete("/v1/auth/me", headers=headers).status_code, 200)
        with self.database.tx() as conn:
            self.assertIsNone(conn.one("SELECT 1 AS x FROM akzsa_usage WHERE user_id = :u", {"u": uid}))
            self.assertIsNone(conn.one("SELECT 1 AS x FROM akzsa_subscriptions WHERE user_id = :u", {"u": uid}))


if __name__ == "__main__":
    unittest.main()
