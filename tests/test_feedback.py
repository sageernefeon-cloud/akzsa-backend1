import os
from unittest import mock

from app import db as dbmod
from app import feedback

from tests.test_quota_billing import Base


class FeedbackTests(Base):
    def test_send_list_done_and_delete(self):
        feedback.SENDS.reset()
        signed = self.client.post("/v1/auth/signup", json={"email": "fb@example.com", "password": "Str0ng-pass-99",
                                                          "name": "Ravi", "phone": "+919800000077"}).json()
        auth = {"Authorization": "Bearer " + signed["access_token"]}
        self.assertEqual(self.client.post("/v1/feedback", json={}, headers=auth).status_code, 400)
        self.assertEqual(self.client.post("/v1/feedback", json={"rating": 5}).status_code, 401)
        self.assertEqual(self.client.post("/v1/feedback", json={"rating": 4, "message": "Add themes"}, headers=auth).status_code, 200)
        with mock.patch.dict(os.environ, {"AKZSA_ADMIN_KEY": "k" * 32}):
            admin = {"X-Admin-Key": "k" * 32}
            data = self.client.get("/v1/admin/feedback", headers=admin).json()
            self.assertEqual((data["total"], data["average"], data["feedback"][0]["message"]), (1, 4.0, "Add themes"))
            done = self.client.post(f"/v1/admin/feedback/{data['feedback'][0]['id']}/done", headers=admin)
            self.assertEqual(done.status_code, 200)
            self.assertEqual(self.client.get("/v1/admin/feedback", headers=admin).json()["total"], 0)
        self.assertEqual(self.client.delete("/v1/auth/me", headers=auth).status_code, 200)
        with dbmod.get_database().tx() as conn:
            self.assertEqual(conn.one("SELECT COUNT(*) AS n FROM akzsa_feedback")["n"], 0)
