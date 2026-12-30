"""The 14 day Pro trial for new accounts."""
from app import quota

from tests.test_quota_billing import Base


class TrialTests(Base):
    ENV = {"AKZSA_TRIAL_DAYS": "14"}

    def _signup(self, email, phone):
        r = self.client.post("/v1/auth/signup", json={"email": email, "password": "Str0ng-pass-99", "name": "Ravi", "phone": phone})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_new_account_gets_14_days_then_free(self):
        user = self._signup("trial1@example.com", "+919800000001")["user"]["id"]
        self.assertEqual(quota.plan_of(user), "pro")
        later = quota._now() + 14 * quota.SECONDS_PER_DAY + 5
        self.assertEqual(quota.plan_of(user, later), "free")

    def test_delete_and_sign_up_again_gives_no_second_trial(self):
        first = self._signup("trial2@example.com", "+919800000002")
        r = self.client.delete("/v1/auth/me", headers={"Authorization": f"Bearer {first['access_token']}"})
        self.assertEqual(r.status_code, 200, r.text)
        same_email = self._signup("trial2@example.com", "+919800000003")["user"]["id"]
        same_phone = self._signup("other@example.com", "+919800000002")["user"]["id"]
        self.assertEqual(quota.plan_of(same_email), "free")
        self.assertEqual(quota.plan_of(same_phone), "free")

    def test_reminder_two_days_before_and_trial_flag(self):
        from app import notifications
        user = self._signup("trial9@example.com", "+919800000009")["user"]["id"]
        self.assertTrue(quota.snapshot(user)["trial"])
        end = quota.snapshot(user)["expires_at"]
        day = quota.SECONDS_PER_DAY
        self.assertEqual(notifications.run_jobs(end - 3 * day + 60)["reminders"], 0)
        self.assertEqual(notifications.run_jobs(end - 2 * day + 60)["reminders"], 1)
        self.assertEqual(notifications.run_jobs(end - 2 * day + 600)["reminders"], 0)
        self.assertEqual(notifications.run_jobs(end + 60)["reminders"], 1)
        quota.grant_pro(user, 30)
        self.assertFalse(quota.snapshot(user)["trial"])
