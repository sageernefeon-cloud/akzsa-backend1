"""Accounts: security helpers, signup/login/sessions, Google sign-in, password reset, devices, email and push.

Plain unittest (runs under pytest too). Uses an in-memory SQLite database and fake network responses.
"""
import base64
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app import accounts, google_id, mail, push, security
from app.accounts import AccountError
from app.db import Database

PRODUCTION_SCRYPT = (security._SCRYPT_N, security._SCRYPT_R, security._SCRYPT_P)
SECRET = "x" * 48
AUDIENCE = "web-client-id.apps.googleusercontent.com"


def _rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


GOOGLE_KEY = _rsa_key()


def google_token(**overrides):
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com", "aud": AUDIENCE, "sub": "g-1001", "email": "Asha@Example.com",
        "email_verified": True, "name": "Asha Rao", "iat": now, "exp": now + 3600,
    }
    claims.update(overrides)
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, GOOGLE_KEY, algorithm="RS256")


def public_key_of(_token):
    return GOOGLE_KEY.public_key()


class Base(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"AKZSA_JWT_SECRET": SECRET})
        self.env.start()
        self.fast_hash = patch.object(security, "_SCRYPT_N", 2 ** 10)   # tests do not need the production cost
        self.fast_hash.start()
        self.db = Database(sqlite_path=":memory:")

    def tearDown(self):
        self.db.close()
        self.fast_hash.stop()
        self.env.stop()

    def signup(self, email="asha@example.com", password="correct-horse-9", phone=None, name="Asha Rao"):
        # One phone number per account: the first signup in a test gets 9876543210, the next ones 9876543211, ...
        if phone is None:
            phone = str(9876543210 + self.__dict__.setdefault("_signups", 0))
            self._signups += 1
        return accounts.signup(self.db, email, password, name, phone)


class SecurityTests(Base):
    def test_password_round_trip_and_wrong_password(self):
        stored = security.hash_password("correct-horse-9")
        self.assertTrue(stored.startswith("scrypt$"))
        self.assertTrue(security.verify_password("correct-horse-9", stored))
        self.assertFalse(security.verify_password("correct-horse-8", stored))
        self.assertFalse(security.verify_password("x", "garbage"))
        self.assertNotEqual(stored, security.hash_password("correct-horse-9"))  # random salt

    def test_production_scrypt_parameters(self):
        self.assertEqual(PRODUCTION_SCRYPT, (2 ** 15, 8, 3))   # OWASP-listed: about 32 MiB per hash
        with patch.object(security, "_SCRYPT_N", PRODUCTION_SCRYPT[0]):
            stored = security.hash_password("correct-horse-9")
        self.assertTrue(stored.startswith("scrypt$32768$8$3$"))
        self.assertTrue(security.verify_password("correct-horse-9", stored))

    def test_password_policy(self):
        for bad in ["short", "password", "aaaaaaaaaa", "x" * 129]:
            with self.assertRaises(ValueError, msg=bad):
                security.validate_password(bad)
        security.validate_password("a-fine-passphrase")

    def test_email_normalisation(self):
        self.assertEqual(security.normalize_email("  Asha@Example.COM "), "asha@example.com")
        for bad in ["", "no-at-sign", "a@b", "a..b@example.com", "a b@example.com", "@example.com", "x" * 250 + "@a.com"]:
            with self.assertRaises(ValueError, msg=bad):
                security.normalize_email(bad)

    def test_phone_normalisation(self):
        good = {
            "9876543210": "+919876543210", "98765 43210": "+919876543210", "+91 98765-43210": "+919876543210",
            "09876543210": "+919876543210", "919876543210": "+919876543210", "0091 9876543210": "+919876543210",
            "+1 415 555 2671": "+14155552671", "+44 7911 123456": "+447911123456",
        }
        for raw, expected in good.items():
            self.assertEqual(security.normalize_phone(raw), expected, raw)
        for bad in ["", "12345", "5876543210", "+91 12345 67890", "abc", "+0123456789", "98765432101234567"]:
            with self.assertRaises(ValueError, msg=bad):
                security.normalize_phone(bad)

    def test_access_token_round_trip_and_rejections(self):
        token, ttl = security.create_access_token("user-1")
        self.assertEqual(ttl, 3600)
        self.assertEqual(security.decode_access_token(token), "user-1")
        self.assertEqual(security.user_id_from_header(f"Bearer {token}"), "user-1")
        self.assertEqual(security.user_id_from_header(f"bearer {token}"), "user-1")
        self.assertIsNone(security.user_id_from_header(token))                 # no scheme
        self.assertIsNone(security.user_id_from_header("Bearer " + token[:-3] + "abc"))  # tampered
        self.assertIsNone(security.user_id_from_header("Bearer not-a-token"))
        self.assertIsNone(security.user_id_from_header(""))
        now = int(time.time())
        base = {"sub": "u", "iat": now - 7200, "iss": "akzsa", "aud": "akzsa-app", "typ": "access"}
        expired = jwt.encode({**base, "exp": now - 3600}, SECRET, algorithm="HS256")
        self.assertIsNone(security.user_id_from_header(f"Bearer {expired}"))
        wrong_type = jwt.encode({**base, "exp": now + 3600, "typ": "refresh"}, SECRET, algorithm="HS256")
        self.assertIsNone(security.user_id_from_header(f"Bearer {wrong_type}"))
        wrong_secret = jwt.encode({**base, "exp": now + 3600}, "y" * 48, algorithm="HS256")
        self.assertIsNone(security.user_id_from_header(f"Bearer {wrong_secret}"))
        unsigned = jwt.encode({**base, "exp": now + 3600}, None, algorithm="none")
        self.assertIsNone(security.user_id_from_header(f"Bearer {unsigned}"))

    def test_short_secret_means_not_configured(self):
        with patch.dict(os.environ, {"AKZSA_JWT_SECRET": "too-short"}):
            self.assertFalse(security.jwt_configured())
            self.assertIsNone(security.user_id_from_header("Bearer anything"))

    def test_reset_code_shape_and_hash_is_bound_to_user(self):
        code = security.new_reset_code()
        self.assertRegex(code, r"^\d{6}$")
        self.assertNotEqual(security.hash_reset_code("u1", code), security.hash_reset_code("u2", code))


class SignupLoginTests(Base):
    def test_signup_returns_session_and_stores_normalised_data(self):
        session = self.signup(email="  Asha@Example.com ")
        self.assertEqual(session["user"]["email"], "asha@example.com")
        self.assertEqual(session["user"]["phone"], "+919876543210")
        self.assertTrue(session["user"]["has_password"])
        self.assertFalse(session["user"]["needs_phone"])
        self.assertEqual(security.decode_access_token(session["access_token"]), session["user"]["id"])
        with self.db.tx() as conn:
            row = conn.one("SELECT * FROM users")
            self.assertNotIn("correct-horse", row["password_hash"])
            tokens = conn.all("SELECT token_hash FROM refresh_tokens")
            self.assertEqual(len(tokens), 1)
            self.assertNotEqual(tokens[0]["token_hash"], session["refresh_token"])  # only the hash is stored

    def test_duplicate_email_and_bad_input(self):
        self.signup()
        with self.assertRaises(AccountError) as dup:
            self.signup(email="ASHA@example.com")
        self.assertEqual(dup.exception.status, 409)
        for kwargs in [{"email": "nope"}, {"password": "short"}, {"phone": "123"}]:
            with self.assertRaises(AccountError) as bad:
                self.signup(email=kwargs.get("email", "new@example.com"), password=kwargs.get("password", "correct-horse-9"),
                            phone=kwargs.get("phone", "9876543210"))
            self.assertEqual(bad.exception.status, 400)

    def test_login_success_and_uniform_failure(self):
        self.signup()
        ok = accounts.login(self.db, "Asha@example.com", "correct-horse-9")
        self.assertEqual(ok["user"]["email"], "asha@example.com")
        messages = set()
        for email, password in [("asha@example.com", "wrong-password"), ("nobody@example.com", "correct-horse-9"), ("not-an-email", "x")]:
            with self.assertRaises(AccountError) as err:
                accounts.login(self.db, email, password)
            self.assertEqual(err.exception.status, 401)
            messages.add(err.exception.message)
        self.assertEqual(len(messages), 1)  # the same answer whether or not the account exists

    def test_refresh_rotates_and_old_token_stops_working(self):
        first = self.signup()
        second = accounts.refresh(self.db, first["refresh_token"])
        self.assertNotEqual(first["refresh_token"], second["refresh_token"])
        self.assertEqual(second["user"]["id"], first["user"]["id"])
        with self.assertRaises(AccountError):
            accounts.refresh(self.db, first["refresh_token"])   # just used: plain 401
        accounts.refresh(self.db, second["refresh_token"])       # the grace-window retry did not end the session

    def test_stolen_token_reuse_ends_every_session(self):
        first = self.signup()
        second = accounts.refresh(self.db, first["refresh_token"])
        with patch.object(accounts, "_now", return_value=int(time.time()) + 60):
            with self.assertRaises(AccountError):
                accounts.refresh(self.db, first["refresh_token"])  # old token shows up a minute later
            with self.assertRaises(AccountError):
                accounts.refresh(self.db, second["refresh_token"])  # so the live one is dead too

    def test_expired_and_unknown_refresh_tokens(self):
        session = self.signup()
        with patch.object(accounts, "_now", return_value=int(time.time()) + security.refresh_ttl_s() + 5):
            with self.assertRaises(AccountError):
                accounts.refresh(self.db, session["refresh_token"])
        with self.assertRaises(AccountError):
            accounts.refresh(self.db, "x" * 40)

    def test_logout_kills_the_refresh_token(self):
        session = self.signup()
        accounts.logout(self.db, session["refresh_token"])
        with self.assertRaises(AccountError):
            accounts.refresh(self.db, session["refresh_token"])
        accounts.logout(self.db, "unknown-token-value")  # harmless

    def test_session_count_is_capped(self):
        self.signup()
        with patch.object(accounts, "MAX_SESSIONS_PER_USER", 3):
            sessions = [accounts.login(self.db, "asha@example.com", "correct-horse-9") for _ in range(6)]
        with self.db.tx() as conn:
            self.assertEqual(conn.one("SELECT COUNT(*) AS n FROM refresh_tokens")["n"], 3)
        accounts.refresh(self.db, sessions[-1]["refresh_token"])   # the newest session always survives

    def test_profile_update_and_account_deletion(self):
        session = self.signup()
        uid = session["user"]["id"]
        updated = accounts.update_profile(self.db, uid, "Asha R", "+91 91234 56789")
        self.assertEqual((updated["name"], updated["phone"]), ("Asha R", "+919123456789"))
        with self.assertRaises(AccountError):
            accounts.update_profile(self.db, uid, None, None)
        with self.assertRaises(AccountError):
            accounts.update_profile(self.db, uid, None, "123")
        accounts.register_device(self.db, uid, "t" * 40)
        accounts.delete_account(self.db, uid)
        with self.db.tx() as conn:
            for table in ("users", "refresh_tokens", "devices", "reset_codes"):
                self.assertEqual(conn.one(f"SELECT COUNT(*) AS n FROM {table}")["n"], 0, table)
        with self.assertRaises(AccountError):
            accounts.refresh(self.db, session["refresh_token"])


class GoogleTests(Base):
    def google(self, token=None, phone=None):
        return accounts.google_login(self.db, token or google_token(), [AUDIENCE], phone, key_getter=public_key_of)

    def test_new_google_user_has_no_password_and_needs_a_phone(self):
        session = self.google()
        self.assertTrue(session["is_new"])
        user = session["user"]
        self.assertEqual((user["email"], user["name"]), ("asha@example.com", "Asha Rao"))
        self.assertFalse(user["has_password"])
        self.assertTrue(user["has_google"])
        self.assertTrue(user["needs_phone"])

    def test_returning_google_user_and_phone_is_set_once(self):
        self.google(phone="9876543210")
        again = self.google(phone="9123456789")
        self.assertFalse(again["is_new"])
        self.assertEqual(again["user"]["phone"], "+919876543210")  # a later call cannot overwrite it
        with self.db.tx() as conn:
            self.assertEqual(conn.one("SELECT COUNT(*) AS n FROM users")["n"], 1)

    def test_google_links_to_existing_password_account(self):
        self.signup(name="")
        session = self.google()
        self.assertFalse(session["is_new"])
        self.assertTrue(session["user"]["has_google"] and not session["user"]["has_password"])  # password was never verified
        self.assertEqual(session["user"]["name"], "Asha Rao")   # empty name filled from Google
        self.assertIsNone(session["user"]["phone"])   # nor was the phone: the app asks again

    def test_email_linked_to_another_google_account_is_refused(self):
        self.google()
        with self.assertRaises(AccountError) as err:
            self.google(token=google_token(sub="g-other"))
        self.assertEqual(err.exception.status, 409)

    def test_bad_google_tokens_are_refused(self):
        now = int(time.time())
        bad = {
            "wrong audience": google_token(aud="someone-else"),
            "expired": google_token(iat=now - 7200, exp=now - 3600),
            "unverified email": google_token(email_verified=False),
            "no email": google_token(email=None),
            "wrong issuer": google_token(iss="https://evil.example"),
            "garbage": "not.a.token",
        }
        for label, token in bad.items():
            with self.assertRaises(AccountError, msg=label) as err:
                self.google(token=token)
            self.assertEqual(err.exception.status, 401, label)
        with self.assertRaises(AccountError):
            accounts.google_login(self.db, google_token(), [], None, key_getter=public_key_of)  # not configured
        with self.db.tx() as conn:
            self.assertEqual(conn.one("SELECT COUNT(*) AS n FROM users")["n"], 0)

    def test_token_signed_by_a_different_key_is_refused(self):
        forged = jwt.encode(
            {"iss": "https://accounts.google.com", "aud": AUDIENCE, "sub": "g-9", "email": "a@b.co", "email_verified": True,
             "iat": int(time.time()), "exp": int(time.time()) + 600},
            _rsa_key(), algorithm="RS256",
        )
        with self.assertRaises(AccountError):
            self.google(token=forged)


class PasswordResetTests(Base):
    def start(self, email="asha@example.com"):
        return accounts.start_password_reset(self.db, email)

    def test_unknown_or_invalid_email_returns_nothing(self):
        self.assertIsNone(self.start("nobody@example.com"))
        self.assertIsNone(self.start("not-an-email"))

    def test_full_reset_flow_ends_sessions_and_old_password(self):
        session = self.signup()
        email, name, code = self.start()
        self.assertEqual((email, name), ("asha@example.com", "Asha Rao"))
        user = accounts.finish_password_reset(self.db, "ASHA@example.com", code, "brand-new-pass-7")
        self.assertEqual(user["email"], "asha@example.com")
        with self.assertRaises(AccountError):
            accounts.login(self.db, "asha@example.com", "correct-horse-9")
        accounts.login(self.db, "asha@example.com", "brand-new-pass-7")
        with self.assertRaises(AccountError):
            accounts.refresh(self.db, session["refresh_token"])     # signed out everywhere
        with self.assertRaises(AccountError):
            accounts.finish_password_reset(self.db, "asha@example.com", code, "another-pass-88")  # code works once

    def test_wrong_code_is_counted_and_locks_after_five(self):
        self.signup()
        _, _, code = self.start()
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(accounts.RESET_MAX_ATTEMPTS):
            with self.assertRaises(AccountError):
                accounts.finish_password_reset(self.db, "asha@example.com", wrong, "brand-new-pass-7")
        with self.assertRaises(AccountError):   # even the right code is dead now
            accounts.finish_password_reset(self.db, "asha@example.com", code, "brand-new-pass-7")
        accounts.login(self.db, "asha@example.com", "correct-horse-9")  # password untouched

    def test_expired_code(self):
        self.signup()
        _, _, code = self.start()
        with patch.object(accounts, "_now", return_value=int(time.time()) + accounts.RESET_CODE_TTL_S + 5):
            with self.assertRaises(AccountError):
                accounts.finish_password_reset(self.db, "asha@example.com", code, "brand-new-pass-7")

    def test_resend_cooldown_then_new_code_replaces_old(self):
        self.signup()
        _, _, first = self.start()
        self.assertIsNone(self.start())   # inside the cooldown
        with patch.object(accounts, "_now", return_value=int(time.time()) + accounts.RESET_RESEND_COOLDOWN_S + 1):
            result = self.start()
            self.assertIsNotNone(result)
            second = result[2]
        if second != first:
            with self.assertRaises(AccountError):
                accounts.finish_password_reset(self.db, "asha@example.com", first, "brand-new-pass-7")
        accounts.finish_password_reset(self.db, "asha@example.com", second, "brand-new-pass-7")

    def test_input_checks(self):
        self.signup()
        self.start()
        for email, code, password, status in [
            ("asha@example.com", "12ab56", "brand-new-pass-7", 400),
            ("asha@example.com", "123456", "short", 400),
            ("nobody@example.com", "123456", "brand-new-pass-7", 400),
            ("not-an-email", "123456", "brand-new-pass-7", 400),
        ]:
            with self.assertRaises(AccountError) as err:
                accounts.finish_password_reset(self.db, email, code, password)
            self.assertEqual(err.exception.status, status)

    def test_google_only_account_can_set_a_password_through_reset(self):
        GoogleTests.google(self)
        _, _, code = self.start()
        accounts.finish_password_reset(self.db, "asha@example.com", code, "brand-new-pass-7")
        self.assertTrue(accounts.login(self.db, "asha@example.com", "brand-new-pass-7")["user"]["has_google"])


class DeviceTests(Base):
    def test_register_move_cap_and_unregister(self):
        a = self.signup(email="a@example.com")["user"]["id"]
        b = self.signup(email="b@example.com")["user"]["id"]
        accounts.register_device(self.db, a, "token-aaaaaaaaaaaaaaaaaaaa")
        accounts.register_device(self.db, a, "token-aaaaaaaaaaaaaaaaaaaa")      # same token again: still one row
        self.assertEqual(accounts.device_tokens(self.db, a), ["token-aaaaaaaaaaaaaaaaaaaa"])
        accounts.register_device(self.db, b, "token-aaaaaaaaaaaaaaaaaaaa")      # phone changed account: token moves
        self.assertEqual(accounts.device_tokens(self.db, a), [])
        self.assertEqual(len(accounts.device_tokens(self.db, b)), 1)
        accounts.unregister_device(self.db, a, "token-aaaaaaaaaaaaaaaaaaaa")     # not a's token: nothing happens
        self.assertEqual(len(accounts.device_tokens(self.db, b)), 1)
        for i in range(accounts.MAX_DEVICES_PER_USER + 3):
            accounts.register_device(self.db, b, f"token-{i:020d}")
        kept = accounts.device_tokens(self.db, b)
        self.assertLessEqual(len(kept), accounts.MAX_DEVICES_PER_USER)
        self.assertIn(f"token-{accounts.MAX_DEVICES_PER_USER + 2:020d}", kept)   # the newest registration survives
        accounts.drop_devices(self.db, accounts.device_tokens(self.db, b))
        self.assertEqual(accounts.device_tokens(self.db, b), [])


class FakeResponse:
    def __init__(self, status=200, body=None, text=""):
        self.status_code, self._body, self.text = status, body or {}, text or json.dumps(body or {})

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("http error")


class MailTests(unittest.TestCase):
    def test_reset_email_content_and_escaping(self):
        subject, html_body, text = mail.reset_code_email("<b>Asha</b> Rao", "482913", 15)
        self.assertNotIn("482913", subject)
        self.assertIn("482913", html_body)
        self.assertIn("482913", text)
        self.assertNotIn("<b>Asha</b>", html_body)       # name is escaped
        self.assertIn("&lt;b&gt;Asha", html_body)
        self.assertIn("15 minutes", html_body)
        self.assertIn("nefeon", html_body.lower())

    def test_password_changed_email(self):
        subject, html_body, text = mail.password_changed_email("")
        self.assertIn("Hi there,", text)
        self.assertIn("changed", subject.lower())

    def test_send_without_key_is_a_quiet_no(self):
        with patch.dict(os.environ, {"RESEND_API_KEY": ""}), patch.object(mail.httpx, "post") as post:
            self.assertFalse(mail.send_email("a@b.co", "s", "<p>h</p>", "t"))
            post.assert_not_called()

    def test_send_posts_to_resend_with_the_domain_sender(self):
        env = {"RESEND_API_KEY": "re_test", "RESEND_FROM": "AKZSA <no-reply@nefeon.site>"}
        with patch.dict(os.environ, env), patch.object(mail.httpx, "post", return_value=FakeResponse(200)) as post:
            self.assertTrue(mail.send_email("a@b.co", "Subj", "<p>h</p>", "t"))
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://api.resend.com/emails")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer re_test")
        self.assertEqual(kwargs["json"]["from"], "AKZSA <no-reply@nefeon.site>")
        self.assertEqual(kwargs["json"]["to"], ["a@b.co"])

    def test_retries_once_on_server_error_but_not_on_client_error(self):
        with patch.dict(os.environ, {"RESEND_API_KEY": "re_test"}), patch.object(mail.time, "sleep"):
            with patch.object(mail.httpx, "post", side_effect=[FakeResponse(503), FakeResponse(200)]) as post:
                self.assertTrue(mail.send_email("a@b.co", "s", "h", "t"))
                self.assertEqual(post.call_count, 2)
            with patch.object(mail.httpx, "post", return_value=FakeResponse(422)) as post:
                self.assertFalse(mail.send_email("a@b.co", "s", "h", "t"))
                self.assertEqual(post.call_count, 1)
            with patch.object(mail.httpx, "post", side_effect=mail.httpx.HTTPError("boom")):
                self.assertFalse(mail.send_email("a@b.co", "s", "h", "t"))   # never raises


class PushTests(Base):
    def setUp(self):
        super().setUp()
        pem = _rsa_key().private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode()
        self.sa = {"client_email": "svc@proj.iam.gserviceaccount.com", "private_key": pem, "project_id": "akzsa-proj"}
        push.set_client(push.FcmClient(self.sa))

    def tearDown(self):
        push.set_client(None)
        super().tearDown()

    def test_service_account_loading_accepts_json_and_base64(self):
        raw = json.dumps(self.sa)
        self.assertEqual(push._load_service_account(raw)["project_id"], "akzsa-proj")
        self.assertEqual(push._load_service_account(base64.b64encode(raw.encode()).decode())["project_id"], "akzsa-proj")
        self.assertIsNone(push._load_service_account(""))
        self.assertIsNone(push._load_service_account("{not json"))
        self.assertIsNone(push._load_service_account(json.dumps({"project_id": "x"})))

    def test_send_ok_invalid_and_error(self):
        token_reply = FakeResponse(200, {"access_token": "at-1", "expires_in": 3600})
        client = push.get_client()
        with patch.object(push.httpx, "post", side_effect=[token_reply, FakeResponse(200)]) as post:
            self.assertEqual(client.send("dev-token", "Hello", "World", {"k": 1}), "ok")
        fcm_call = post.call_args_list[1]
        self.assertEqual(fcm_call.kwargs["headers"]["Authorization"], "Bearer at-1")
        self.assertEqual(fcm_call.kwargs["json"]["message"]["data"], {"k": "1"})   # data values are strings
        self.assertIn("akzsa-proj", fcm_call.args[0])
        with patch.object(push.httpx, "post", side_effect=[FakeResponse(404, text='{"error":{"status":"NOT_FOUND"}}')]) as post:
            self.assertEqual(client.send("dead", "t", "b"), "invalid")             # access token was cached: one call only
        with patch.object(push.httpx, "post", side_effect=[FakeResponse(500)]):
            self.assertEqual(client.send("dev", "t", "b"), "error")
        with patch.object(push.httpx, "post", side_effect=[FakeResponse(400, text="INVALID_ARGUMENT bad payload")]):
            self.assertEqual(client.send("dev", "t", "b"), "error")                # a payload mistake must not delete devices

    def test_not_configured_client_does_nothing(self):
        self.assertEqual(push.FcmClient(None).send("t", "a", "b"), "error")

    def test_notify_user_sends_to_every_device_and_prunes_dead_ones(self):
        uid = self.signup()["user"]["id"]
        for token in ("good-token-aaaaaaaaaaaa", "dead-token-bbbbbbbbbbbb"):
            accounts.register_device(self.db, uid, token)
        replies = {"good-token-aaaaaaaaaaaa": "ok", "dead-token-bbbbbbbbbbbb": "invalid"}
        with patch.object(push.FcmClient, "send", side_effect=lambda self_, token, *a, **k: replies[token], autospec=True):
            result = push.notify_user(self.db, uid, "Hi", "There")
        self.assertEqual(result, {"devices": 2, "sent": 1, "removed": 1})
        self.assertEqual(accounts.device_tokens(self.db, uid), ["good-token-aaaaaaaaaaaa"])

    def test_public_firebase_config_needs_all_four_values(self):
        with patch.dict(os.environ, {"FIREBASE_APP_ID": "1:2:android:3", "FIREBASE_API_KEY": "k", "FIREBASE_SENDER_ID": "99"}):
            self.assertEqual(push.public_firebase_config()["project_id"], "akzsa-proj")   # from the service account
        with patch.dict(os.environ, {"FIREBASE_APP_ID": "", "FIREBASE_API_KEY": "k", "FIREBASE_SENDER_ID": "99"}):
            self.assertIsNone(push.public_firebase_config())


class GoogleModuleTests(unittest.TestCase):
    def test_no_audience_means_not_configured(self):
        with self.assertRaises(google_id.GoogleTokenError):
            google_id.verify_google_id_token(google_token(), [], public_key_of)

    def test_accepts_any_listed_audience(self):
        claims = google_id.verify_google_id_token(google_token(), ["other-id", AUDIENCE], public_key_of)
        self.assertEqual(claims, {"sub": "g-1001", "email": "asha@example.com", "name": "Asha Rao"})


if __name__ == "__main__":
    unittest.main()
