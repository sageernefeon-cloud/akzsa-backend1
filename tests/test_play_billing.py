"""Google Play Billing: verify, notifications (RTDN), renewals, cancel, expiry, refunds, ownership, offers."""
import base64
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_notifications_admin import ADMIN, Setup  # noqa: E402

from app import play_billing, quota  # noqa: E402
from app import db as dbmod  # noqa: E402

RTDN_SECRET = "r" * 32
TOKEN_A = "token-a-" + "x" * 30
TOKEN_B = "token-b-" + "y" * 30
ACTIVE, CANCELED, EXPIRED, HOLD, GRACE, PENDING = (
    "SUBSCRIPTION_STATE_ACTIVE", "SUBSCRIPTION_STATE_CANCELED", "SUBSCRIPTION_STATE_EXPIRED",
    "SUBSCRIPTION_STATE_ON_HOLD", "SUBSCRIPTION_STATE_IN_GRACE_PERIOD", "SUBSCRIPTION_STATE_PENDING",
)


def rfc3339(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(epoch))


def purchase(account=None, state=ACTIVE, days=30, order="GPA.1111-2222-3333-44444", base="monthly", offer=None, test=False,
             product="akzsa_pro", acknowledged=False, linked=None):
    data = {
        "kind": "androidpublisher#subscriptionPurchaseV2", "startTime": rfc3339(time.time() - 60), "regionCode": "IN",
        "subscriptionState": state,
        "acknowledgementState": "ACKNOWLEDGEMENT_STATE_ACKNOWLEDGED" if acknowledged else "ACKNOWLEDGEMENT_STATE_PENDING",
        "lineItems": [{
            "productId": product, "expiryTime": rfc3339(time.time() + days * 86400), "latestSuccessfulOrderId": order,
            "autoRenewingPlan": {"autoRenewEnabled": state == ACTIVE, "recurringPrice": {"currencyCode": "INR", "units": "199", "nanos": 0}},
            "offerDetails": {"basePlanId": base, **({"offerId": offer} if offer else {})},
        }],
    }
    if account:
        data["externalAccountIdentifiers"] = {"obfuscatedExternalAccountId": account}
    if test:
        data["testPurchase"] = {}
    if linked:
        data["linkedPurchaseToken"] = linked
    return data


class FakePlay:
    configured = True

    def __init__(self):
        self.subs, self.acked, self.fail = {}, [], None

    def get_subscription(self, token):
        if self.fail:
            raise self.fail
        if token not in self.subs:
            raise play_billing.PlayError("unknown purchase", 404, transient=False)
        return self.subs[token]

    def acknowledge(self, product, token):
        self.acked.append(token)
        self.subs[token]["acknowledgementState"] = "ACKNOWLEDGEMENT_STATE_ACKNOWLEDGED"
        return True


def rtdn_body(message):
    return {"message": {"data": base64.b64encode(json.dumps(message).encode()).decode()}, "subscription": "projects/x/subscriptions/y"}


def sub_event(token, kind=4):
    return {"version": "1.0", "packageName": "com.nefeon.akzsa", "eventTimeMillis": "1",
            "subscriptionNotification": {"version": "1.0", "notificationType": kind, "purchaseToken": token, "subscriptionId": "akzsa_pro"}}


class PlayBase(Setup):
    ENV = {"AKZSA_PLAY_RTDN_SECRET": RTDN_SECRET}

    def setUp(self):
        super().setUp()
        play_billing.reset_schema_cache()
        play_billing.VERIFY_LIMITER.reset()
        self.play = FakePlay()
        play_billing.set_client(self.play)

    def tearDown(self):
        play_billing.set_client(None)
        play_billing.reset_schema_cache()
        super().tearDown()

    def verify(self, headers, token=TOKEN_A, product="akzsa_pro"):
        return self.client.post("/v1/billing/play/verify", headers=headers, json={"product_id": product, "purchase_token": token})

    def rtdn(self, message, token=RTDN_SECRET):
        return self.client.post(f"/v1/billing/play/rtdn?token={token}", json=rtdn_body(message))

    def plan(self, headers):
        return self.client.get("/v1/usage", headers=headers).json()["plan"]

    def payments(self):
        with dbmod.get_database().tx() as conn:
            return conn.all("SELECT * FROM akzsa_payments ORDER BY created_at, id")


class VerifyTests(PlayBase):
    def test_a_real_purchase_switches_pro_on_acknowledges_and_records_it_once(self):
        h, uid = self.signup()
        self.play.subs[TOKEN_A] = purchase(account=uid)
        r = self.verify(h)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["pro"])
        self.assertAlmostEqual(body["expires_at"], time.time() + 30 * 86400, delta=120)      # Google's time, not "30 days from now"
        self.assertEqual(self.plan(h), "pro")
        self.assertEqual(self.play.acked, [TOKEN_A])
        rows = self.payments()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["provider"], rows[0]["status"], rows[0]["amount_paise"], rows[0]["plan"]), ("google_play", "paid", 19900, "monthly"))
        self.assertIn("Payment received - Pro is on", [i["title"] for i in self.inbox(h)["items"]])
        # sending the same purchase again changes nothing and does not pay or notify twice
        self.assertEqual(self.verify(h).status_code, 200)
        self.assertEqual(len(self.payments()), 1)
        self.assertEqual(sum(1 for i in self.inbox(h)["items"] if i["title"].startswith("Payment received")), 1)

    def test_somebody_elses_purchase_token_is_refused(self):
        h1, uid1 = self.signup("a@example.com", "9876543210")
        h2, _ = self.signup("b@example.com", "9123456780")
        self.play.subs[TOKEN_A] = purchase(account=uid1)
        self.assertEqual(self.verify(h2).status_code, 403)
        self.assertEqual(self.plan(h2), "free")
        self.assertEqual(self.verify(h1).status_code, 200)
        self.assertEqual(self.verify(h2).status_code, 403)          # and still refused once the owner has used it

    def test_a_token_without_an_account_id_belongs_to_the_first_caller_only(self):
        h1, _ = self.signup("a@example.com", "9876543210")
        h2, _ = self.signup("b@example.com", "9123456780")
        self.play.subs[TOKEN_A] = purchase()
        self.assertEqual(self.verify(h1).status_code, 200)
        self.assertEqual(self.verify(h2).status_code, 403)
        self.assertEqual(self.plan(h2), "free")

    def test_wrong_product_unknown_token_and_google_being_down(self):
        h, uid = self.signup()
        self.assertEqual(self.verify(h, product="something_else").status_code, 400)
        self.play.subs[TOKEN_A] = purchase(account=uid, product="other_app_product")
        self.assertEqual(self.verify(h).status_code, 400)
        self.assertEqual(self.verify(h, token=TOKEN_B).status_code, 400)            # Google has never heard of it
        self.play.fail = play_billing.PlayError("network", None, transient=True)
        self.assertEqual(self.verify(h, token=TOKEN_B).status_code, 502)
        self.assertEqual(self.plan(h), "free")

    def test_needs_a_signed_in_person_and_a_configured_server(self):
        self.assertEqual(self.client.post("/v1/billing/play/verify", json={"product_id": "akzsa_pro", "purchase_token": TOKEN_A}).status_code, 401)
        h, _ = self.signup()
        play_billing.set_client(play_billing.PlayClient(None))
        self.assertEqual(self.verify(h).status_code, 503)

    def test_a_pending_purchase_gives_no_pro_until_it_completes(self):
        h, uid = self.signup()
        self.play.subs[TOKEN_A] = purchase(account=uid, state=PENDING)
        body = self.verify(h).json()
        self.assertFalse(body["pro"])
        self.assertEqual(self.plan(h), "free")
        self.assertEqual(self.payments(), [])
        self.play.subs[TOKEN_A] = purchase(account=uid, state=ACTIVE)
        self.assertTrue(self.verify(h).json()["pro"])

    def test_test_purchases_are_free_of_revenue_and_can_be_switched_off(self):
        h, uid = self.signup()
        self.play.subs[TOKEN_A] = purchase(account=uid, test=True)
        self.assertTrue(self.verify(h).json()["pro"])
        self.assertEqual(self.payments()[0]["amount_paise"], 0)
        h2, uid2 = self.signup("b@example.com", "9123456780")
        self.play.subs[TOKEN_B] = purchase(account=uid2, test=True, order="GPA.9999-0000-0000-00001")
        with patch.dict(os.environ, {"AKZSA_PLAY_ALLOW_TEST": "false"}):
            self.assertFalse(self.verify(h2, token=TOKEN_B).json()["pro"])
        self.assertEqual(self.plan(h2), "free")


class NotificationTests(PlayBase):
    def test_wrong_or_missing_secret_is_refused(self):
        self.assertEqual(self.rtdn(sub_event(TOKEN_A), token="nope").status_code, 401)
        with patch.dict(os.environ, {"AKZSA_PLAY_RTDN_SECRET": ""}):
            self.assertEqual(self.rtdn(sub_event(TOKEN_A), token="").status_code, 404)

    def test_renewal_extends_pro_and_adds_a_payment(self):
        h, uid = self.signup()
        self.play.subs[TOKEN_A] = purchase(account=uid, days=30)
        self.verify(h)
        first = self.client.get("/v1/usage", headers=h).json()["expires_at"]
        self.play.subs[TOKEN_A] = purchase(account=uid, days=60, order="GPA.1111-2222-3333-44444..0", acknowledged=True)
        self.assertEqual(self.rtdn(sub_event(TOKEN_A, 2)).status_code, 200)
        self.assertGreater(self.client.get("/v1/usage", headers=h).json()["expires_at"], first + 25 * 86400)
        self.assertEqual(len(self.payments()), 2)

    def test_a_purchase_the_app_never_reported_is_found_by_its_account_id(self):
        h, uid = self.signup()
        self.play.subs[TOKEN_A] = purchase(account=uid)         # the phone died before calling verify
        self.assertEqual(self.plan(h), "free")
        self.assertEqual(self.rtdn(sub_event(TOKEN_A)).json()["result"], "ok")
        self.assertEqual(self.plan(h), "pro")

    def test_a_purchase_we_cannot_match_is_ignored_not_retried(self):
        self.play.subs[TOKEN_A] = purchase()
        r = self.rtdn(sub_event(TOKEN_A))
        self.assertEqual((r.status_code, r.json()["result"]), (200, "unknown_user"))
        self.assertEqual(self.rtdn(sub_event(TOKEN_B)).json().get("ignored"), "unknown purchase")

    def test_google_being_down_makes_pubsub_retry(self):
        self.play.fail = play_billing.PlayError("status 503", 503, transient=True)
        self.assertEqual(self.rtdn(sub_event(TOKEN_A)).status_code, 503)

    def test_cancel_keeps_pro_until_the_paid_time_ends_then_expiry_and_hold_remove_it(self):
        h, uid = self.signup()
        self.play.subs[TOKEN_A] = purchase(account=uid)
        self.verify(h)
        self.play.subs[TOKEN_A] = purchase(account=uid, state=CANCELED, acknowledged=True)
        self.rtdn(sub_event(TOKEN_A, 3))
        self.assertEqual(self.plan(h), "pro")
        self.play.subs[TOKEN_A] = purchase(account=uid, state=GRACE, acknowledged=True)
        self.rtdn(sub_event(TOKEN_A, 6))
        self.assertEqual(self.plan(h), "pro")                    # grace period: still Pro
        self.play.subs[TOKEN_A] = purchase(account=uid, state=HOLD, days=-1, acknowledged=True)
        self.rtdn(sub_event(TOKEN_A, 5))
        self.assertEqual(self.plan(h), "free")                   # account hold: Pro is off
        self.play.subs[TOKEN_A] = purchase(account=uid, state=ACTIVE, acknowledged=True)
        self.rtdn(sub_event(TOKEN_A, 1))
        self.assertEqual(self.plan(h), "pro")                    # payment fixed: back on

    def test_a_refund_takes_back_only_the_play_time_and_keeps_admin_days(self):
        h, uid = self.signup()
        self.play.subs[TOKEN_A] = purchase(account=uid)
        self.verify(h)
        self.play.subs[TOKEN_A] = purchase(account=uid, state=EXPIRED, days=-0.001, acknowledged=True)
        voided = {"packageName": "com.nefeon.akzsa", "voidedPurchaseNotification": {"purchaseToken": TOKEN_A, "orderId": "GPA.1111-2222-3333-44444", "productType": 1, "refundType": 1}}
        self.assertEqual(self.rtdn(voided).status_code, 200)
        self.assertEqual(self.plan(h), "free")
        self.assertEqual(self.payments()[0]["status"], "refunded")
        self.assertIn("Your refund is on its way", [i["title"] for i in self.inbox(h)["items"]])
        # same story, but the person also has 90 days the admin gave them: those stay
        h2, uid2 = self.signup("b@example.com", "9123456780")
        quota.grant_pro(uid2, 90)
        self.play.subs[TOKEN_B] = purchase(account=uid2, order="GPA.5555-0000-0000-00001")
        self.verify(h2, token=TOKEN_B)
        self.play.subs[TOKEN_B] = purchase(account=uid2, state=EXPIRED, days=-0.001, order="GPA.5555-0000-0000-00001", acknowledged=True)
        self.rtdn({"voidedPurchaseNotification": {"purchaseToken": TOKEN_B, "orderId": "GPA.5555-0000-0000-00001", "productType": 1}})
        self.assertEqual(self.plan(h2), "pro")
        self.assertAlmostEqual(self.client.get("/v1/usage", headers=h2).json()["expires_at"], time.time() + 90 * 86400, delta=300)

    def test_deleted_accounts_never_get_pro_back(self):
        h, uid = self.signup()
        self.play.subs[TOKEN_A] = purchase(account=uid)
        self.verify(h)
        self.assertEqual(self.client.delete("/v1/auth/me", headers=h).status_code, 200)
        self.assertEqual(self.rtdn(sub_event(TOKEN_A, 2)).json()["result"], "unknown_user")
        with dbmod.get_database().tx() as conn:
            self.assertEqual(conn.one("SELECT COUNT(*) AS n FROM akzsa_subscriptions WHERE user_id = :u", {"u": uid})["n"], 0)

    def test_other_apps_and_test_messages_are_ignored(self):
        self.assertEqual(self.rtdn({"packageName": "com.other.app", "subscriptionNotification": {"purchaseToken": TOKEN_A}}).json()["ignored"], "other app")
        self.assertEqual(self.rtdn({"packageName": "com.nefeon.akzsa", "testNotification": {"version": "1.0"}}).json()["result"], "test")
        self.assertEqual(self.client.post(f"/v1/billing/play/rtdn?token={RTDN_SECRET}", json={"message": {"data": "!!!"}}).json()["ignored"], "unreadable")


class StackingAndConfigTests(PlayBase):
    def test_admin_or_razorpay_days_are_kept_when_play_is_added_and_when_it_ends(self):
        h, uid = self.signup()
        quota.grant_pro(uid, 90)
        self.play.subs[TOKEN_A] = purchase(account=uid, days=30)
        self.verify(h)
        self.assertAlmostEqual(self.client.get("/v1/usage", headers=h).json()["expires_at"], time.time() + 90 * 86400, delta=300)
        self.play.subs[TOKEN_A] = purchase(account=uid, state=EXPIRED, days=-1, acknowledged=True)
        self.rtdn(sub_event(TOKEN_A, 13))
        self.assertEqual(self.plan(h), "pro")

    def test_plans_and_usage_tell_the_app_what_to_ask_google_for(self):
        h, _ = self.signup()
        play = self.client.get("/v1/billing/plans").json()["play"]
        self.assertEqual(play, {"available": True, "package": "com.nefeon.akzsa", "product_id": "akzsa_pro", "base_plans": {"monthly": "monthly", "yearly": "yearly"}})
        self.assertEqual(self.client.get("/v1/usage", headers=h).json()["play"]["product_id"], "akzsa_pro")

    def test_razorpay_in_app_checkout_can_be_switched_off(self):
        h, _ = self.signup()
        with patch.dict(os.environ, {"AKZSA_RAZORPAY_CHECKOUT": "false"}):
            self.assertEqual(self.client.post("/v1/billing/checkout", headers=h, json={"plan": "monthly"}).status_code, 410)
            self.assertFalse(self.client.get("/v1/usage", headers=h).json()["payments_available"])

    def test_helpers(self):
        self.assertEqual(play_billing._ts("2026-12-16T10:00:00.123456789Z"), 1797415200)
        self.assertEqual(play_billing._ts("garbage"), 0)
        self.assertEqual(play_billing._price_paise({"currencyCode": "INR", "units": "149", "nanos": 500000000}), 14950)
        self.assertEqual(play_billing._price_paise({"currencyCode": "USD", "units": "3"}), 0)
        self.assertEqual(play_billing.plan_for_base_plan("yearly"), "yearly")
        self.assertIsNone(play_billing._load_service_account("not json"))
        self.assertIsNone(play_billing._load_service_account('{"client_email": "a"}'))


class OfferTests(PlayBase):
    def make_offer(self, **fields):
        body = {"title": "Festive 40% off", "action": "pro_yearly", "button_label": "Get offer", "play_offer_id": "festive-40", "play_base_plan_id": "yearly", **fields}
        r = self.client.post("/v1/admin/offers", headers=ADMIN, json=body)
        return r

    def test_admin_can_attach_a_play_offer_and_the_app_gets_the_ids(self):
        h, _ = self.signup()
        r = self.make_offer()
        self.assertEqual(r.status_code, 200, r.text)
        cards = self.client.get("/v1/offers", headers=h).json()["offers"]
        self.assertEqual([(c["play_offer_id"], c["play_base_plan_id"], c["price_paise"]) for c in cards], [("festive-40", "yearly", None)])
        # clearing it again from the admin panel
        oid = r.json()["id"]
        r2 = self.client.put(f"/v1/admin/offers/{oid}", headers=ADMIN, json={"play_offer_id": None, "play_base_plan_id": None, "action": "none"})
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertIsNone(r2.json()["play_offer_id"])

    def test_bad_play_ids_and_non_pro_buttons_are_refused(self):
        self.assertEqual(self.make_offer(play_offer_id="Has Spaces").status_code, 400)
        self.assertEqual(self.make_offer(action="link", link="https://example.com").status_code, 400)

    def test_a_play_only_offer_cannot_be_bought_through_razorpay(self):
        h, _ = self.signup()
        oid = self.make_offer().json()["id"]
        r = self.client.post("/v1/billing/checkout", headers=h, json={"plan": "yearly", "offer_id": oid})
        self.assertEqual(r.status_code, 409)

    def test_using_the_offer_is_counted_and_the_card_disappears_for_that_person(self):
        h, uid = self.signup()
        oid = self.make_offer().json()["id"]
        self.play.subs[TOKEN_A] = purchase(account=uid, base="yearly", offer="festive-40")
        self.verify(h)
        row = self.payments()[0]
        self.assertEqual((row["offer_id"], row["plan"]), (oid, "yearly"))
        self.assertEqual(self.client.get("/v1/offers", headers=h).json()["offers"], [])
        payments = self.client.get("/v1/admin/payments", headers=ADMIN).json()["payments"]
        self.assertEqual(payments[0]["provider"], "google_play")


if __name__ == "__main__":
    unittest.main()
