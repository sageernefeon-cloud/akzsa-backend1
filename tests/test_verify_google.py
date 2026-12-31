"""Google sign-in must not leave a stranger's password on an unverified account."""
from unittest import mock

from app import accounts, google_id
from app import db as dbmod

from tests.test_quota_billing import Base


class LinkTests(Base):
    def test_unverified_password_is_removed_when_the_owner_uses_google(self):
        body = {"email": "owner@example.com", "password": "Str0ng-pass-99", "name": "X", "phone": "+919800000011"}
        old = self.client.post("/v1/auth/signup", json=body).json()
        google = {"sub": "g-1", "email": "owner@example.com", "name": "Owner"}
        with mock.patch.object(google_id, "verify_google_id_token", return_value=google):
            new = accounts.google_login(dbmod.get_database(), "t" * 30, ["aud"])
        self.assertFalse(new["user"]["has_password"])
        self.assertTrue(new["user"]["email_verified"])
        self.assertEqual(self.client.post("/v1/auth/login", json={"email": body["email"], "password": body["password"]}).status_code, 401)
        self.assertEqual(self.client.post("/v1/auth/refresh", json={"refresh_token": old["refresh_token"]}).status_code, 401)
