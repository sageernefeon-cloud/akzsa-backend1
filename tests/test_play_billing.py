"""Google Play verification: entitlement, account matching, pending, errors and refunds. Google is faked."""
import base64
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import offers, play, quota
from app import db as dbmod
from app.db import Database

TOKEN = "purchase-token-0001"


def google(state="SUBSCRIPTION_STATE_ACTIVE", account="u1", linked=None):
    data = {"subscriptionState": state, "acknowledgementState": "ACKNOWLEDGEMENT_STATE_ACKNOWLEDGED",
            "externalAccountIdentifiers": {"obfuscatedExternalAccountId": account},
            "lineItems": [{"productId": "akzsa_pro", "expiryTime": "2099-01-01T00:00:00Z", "offerDetails": {"basePlanId": "monthly"}}]}
    if linked:
        data["linkedPurchaseToken"] = linked
    return data


class PlayTests(unittest.TestCase):
    def setUp(self):
        dbmod.set_database(Database(sqlite_path=":memory:"))
        offers.reset_schema_cache()

    def tearDown(self):
        dbmod.set_database(None)

    def test_active_then_expired(self):
        self.assertTrue(play._store(TOKEN, google(), "u1", False)["first"])
        self.assertEqual(quota.plan_of("u1"), "pro")
        play._store(TOKEN, google("SUBSCRIPTION_STATE_EXPIRED"), "u1", False)
        self.assertEqual(quota.plan_of("u1"), "free")

    def test_another_account_is_refused(self):
        with self.assertRaises(play.HTTPException) as caught:
            play._store(TOKEN, google(), "u2", False)
        self.assertEqual(caught.exception.status_code, 403)

    def test_pending_gives_nothing_and_refund_removes_pro(self):
        play._store(TOKEN, google("SUBSCRIPTION_STATE_PENDING"), "u1", False)
        self.assertEqual(quota.plan_of("u1"), "free")
        play._store(TOKEN, google(), "u1", False)
        play._store(TOKEN, google(), None, True)
        self.assertEqual(quota.plan_of("u1"), "free")

    def test_plan_change_replaces_the_old_token(self):
        play._store(TOKEN, google(), "u1", False)
        play._store("purchase-token-0002", google(linked=TOKEN), "u1", False)
        play._store("purchase-token-0002", google("SUBSCRIPTION_STATE_EXPIRED"), "u1", False)
        self.assertEqual(quota.plan_of("u1"), "free")

    def test_play_offer_card(self):
        card = offers.create({"title": "Sale", "action": "pro_yearly", "price_paise": 500, "play_offer_id": "sale", "play_base_plan_id": "yearly"})
        self.assertIsNone(card["price_paise"])
        self.assertEqual(offers.active_for("u1")[0]["play_offer_id"], "sale")
        with self.assertRaises(ValueError):
            offers.create({"title": "Bad", "action": "pro_monthly", "play_offer_id": "x", "play_base_plan_id": "yearly"})


if __name__ == "__main__":
    unittest.main()
