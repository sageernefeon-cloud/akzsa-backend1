"""Inbox, push to groups, automatic messages, scheduling, offers, refunds, admin settings and the admin API."""
import hashlib
import hmac
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_quota_billing import ADMIN_KEY, WEBHOOK_SECRET, Base  # noqa: E402

from app import accounts, admin_api, billing, notifications, offers, push, quota, settings  # noqa: E402
from app import db as dbmod  # noqa: E402

ADMIN = {"X-Admin-Key": ADMIN_KEY}


class FakeFcm:
    configured = True
    project_id = "test"

    def __init__(self):
        self.sent, self.dead = [], set()

    def send(self, token, title, body, data=None, channel=None):
        self.sent.append({"token": token, "title": title, "body": body, "data": data or {}, "channel": channel})
        return "invalid" if token in self.dead else "ok"


class Setup(Base):
    def setUp(self):
        super().setUp()
        notifications.reset_schema_cache()
        offers.reset_schema_cache()
        admin_api.reset_limiters()
        settings.reset_cache()
        self.fcm = FakeFcm()
        push.set_client(self.fcm)

    def tearDown(self):
        settings.reset_cache()
        notifications.reset_schema_cache()
        offers.reset_schema_cache()
        super().tearDown()

    def device(self, headers, token, version="3.11.0"):
        r = self.client.post("/v1/auth/devices", headers=headers, json={"fcm_token": token * 20, "app_version": version})
        self.assertEqual(r.status_code, 200, r.text)

    def inbox(self, headers):
        r = self.client.get("/v1/notifications", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def send(self, **fields):
        body = {"title": "Hello", "body": "Something new", "kind": "news", "audience": "all", "when": "now", **fields}
        r = self.client.post("/v1/admin/notifications", headers=ADMIN, json=body)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()


class InboxTests(Setup):
    def test_first_device_gets_one_welcome_and_stores_the_app_version(self):
        h, uid = self.signup()
        self.device(h, "a")
        self.device(h, "b")
        items = self.inbox(h)
        self.assertEqual([i["title"] for i in items["items"]], ["Welcome to AKZSA"])
        self.assertEqual(items["unread"], 1)
        self.assertEqual(sum(1 for m in self.fcm.sent if m["title"] == "Welcome to AKZSA"), 1)
        self.assertEqual(self.fcm.sent[0]["channel"], notifications.CHANNEL_ACCOUNT)
        detail = self.client.get(f"/v1/admin/users/{uid}", headers=ADMIN).json()
        self.assertEqual(detail["devices"][0]["app_version"], "3.11.0")
        self.assertIsNotNone(detail["devices"][0]["last_seen_at"])

    def test_read_delete_and_privacy_between_people(self):
        h1, _ = self.signup("a@example.com", "9876543210")
        h2, _ = self.signup("b@example.com", "9123456780")
        self.send()
        mine = self.inbox(h1)["items"][0]
        self.assertEqual(self.client.get("/v1/notifications/unread-count", headers=h1).json(), {"unread": 1})
        # someone else's id changes nothing
        self.assertEqual(self.client.post("/v1/notifications/read", headers=h2, json={"ids": [mine["id"]]}).json()["changed"], 0)
        self.assertEqual(self.client.post("/v1/notifications/read", headers=h1, json={"ids": ["not-mine"]}).json()["changed"], 0)
        self.assertEqual(self.client.get("/v1/notifications/unread-count", headers=h1).json(), {"unread": 1})
        self.assertEqual(self.client.post("/v1/notifications/read", headers=h1, json={"all": True}).json()["unread"], 0)
        self.client.delete(f"/v1/notifications/{mine['id']}", headers=h2)
        self.assertEqual(len(self.inbox(h1)["items"]), 1)         # h2's delete did not touch h1's copy
        self.client.delete(f"/v1/notifications/{mine['id']}", headers=h1)
        self.assertEqual(self.inbox(h1)["items"], [])
        self.assertEqual(self.client.get("/v1/notifications").status_code, 401)

    def test_deleting_the_account_removes_the_inbox(self):
        h, uid = self.signup()
        self.send()
        self.assertEqual(self.client.delete("/v1/auth/me", headers=h).status_code, 200)
        with dbmod.get_database().tx() as conn:
            self.assertEqual(conn.one("SELECT COUNT(*) AS n FROM akzsa_inbox WHERE user_id = :u", {"u": uid})["n"], 0)


class SendingTests(Setup):
    def test_groups_get_only_their_messages_and_the_switch_is_respected(self):
        h_free, free = self.signup("free@example.com", "9876543210")
        h_pro, pro = self.signup("pro@example.com", "9123456780")
        h_off, off = self.signup("off@example.com", "9000000001")
        quota.grant_pro(pro, 30)
        for h, t in ((h_free, "f"), (h_pro, "p"), (h_off, "o")):
            self.device(h, t)
        self.fcm.sent.clear()
        self.client.put("/v1/notifications/prefs", headers=h_off, json={"offers_news": False})
        self.assertFalse(self.client.get("/v1/notifications/prefs", headers=h_off).json()["offers_news"])
        n = self.send(audience="pro", title="Pro only")
        self.assertEqual([m["title"] for m in self.fcm.sent], ["Pro only"])
        self.assertEqual(self.fcm.sent[0]["channel"], notifications.CHANNEL_OFFERS)
        done = self.client.get(f"/v1/admin/notifications/{n['id']}", headers=ADMIN).json()
        self.assertEqual((done["status"], done["target_count"], done["pushed_count"]), ("sent", 1, 1))
        self.send(audience="all", title="News for all")
        titles = lambda h: [i["title"] for i in self.inbox(h)["items"]]
        self.assertIn("News for all", titles(h_free))
        self.assertNotIn("News for all", titles(h_off))          # switched off
        self.assertNotIn("Pro only", titles(h_free))
        self.assertIn("Pro only", titles(h_pro))

    def test_one_person_by_email_can_still_get_an_account_message_when_news_is_off(self):
        h, uid = self.signup("one@example.com", "9876543210")
        self.client.put("/v1/notifications/prefs", headers=h, json={"offers_news": False})
        self.send(audience="user", audience_value="ONE@example.com", kind="account", title="About your account")
        self.assertIn("About your account", [i["title"] for i in self.inbox(h)["items"]])

    def test_a_group_cannot_receive_an_account_message_or_a_bad_link(self):
        self.signup()
        r = self.client.post("/v1/admin/notifications", headers=ADMIN, json={"title": "x", "body": "y", "kind": "account", "audience": "all"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/v1/admin/notifications", headers=ADMIN, json={"title": "x", "body": "y", "link": "javascript:alert(1)"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/v1/admin/notifications", headers=ADMIN, json={"title": "x", "body": "y", "audience": "user", "audience_value": "nobody@example.com"})
        self.assertEqual(r.status_code, 400)

    def test_dead_tokens_are_removed(self):
        h, uid = self.signup()
        self.device(h, "d")
        self.fcm.dead.add("d" * 20)
        self.send()
        self.assertEqual(accounts.device_tokens(dbmod.get_database(), uid), [])
        self.assertEqual(len(self.inbox(h)["items"]), 2)          # welcome + the news: the inbox does not depend on push

    def test_inbox_works_when_push_is_not_configured(self):
        h, _ = self.signup()
        push.set_client(push.FcmClient(None))
        n = self.send()
        self.assertEqual(self.client.get(f"/v1/admin/notifications/{n['id']}", headers=ADMIN).json()["status"], "sent")
        self.assertEqual(len(self.inbox(h)["items"]), 1)

    def test_scheduled_waits_then_sends_once_and_can_be_cancelled(self):
        h, _ = self.signup()
        later = int(time.time()) + 3600
        n = self.send(when="schedule", scheduled_at=later)
        self.assertEqual(n["status"], "scheduled")
        self.assertEqual(notifications.run_jobs(int(time.time()))["scheduled_sent"], 0)
        self.assertEqual(self.inbox(h)["items"], [])
        self.assertEqual(notifications.run_jobs(later + 5)["scheduled_sent"], 1)
        self.assertEqual(notifications.run_jobs(later + 10)["scheduled_sent"], 0)
        self.assertEqual(len(self.inbox(h)["items"]), 1)
        self.assertEqual(self.client.post(f"/v1/admin/notifications/{n['id']}/cancel", headers=ADMIN).status_code, 409)
        m = self.send(when="schedule", scheduled_at=later)
        self.assertEqual(self.client.post(f"/v1/admin/notifications/{m['id']}/cancel", headers=ADMIN).status_code, 200)
        self.assertEqual(notifications.run_jobs(later + 20)["scheduled_sent"], 0)

    def test_sending_twice_at_once_sends_once(self):
        h, _ = self.signup()
        n = notifications.create("T", "B", "news", "all")
        notifications.dispatch(n["id"])
        notifications.dispatch(n["id"])
        self.assertEqual(len(self.inbox(h)["items"]), 1)

    def test_audience_count_and_a_past_time(self):
        self.signup()
        self.assertEqual(self.client.post("/v1/admin/notifications/audience-count", headers=ADMIN, json={"audience": "all"}).json(), {"count": 1})
        r = self.client.post("/v1/admin/notifications", headers=ADMIN, json={"title": "x", "body": "y", "when": "schedule", "scheduled_at": 5})
        self.assertEqual(r.status_code, 400)


class AutomaticMessageTests(Setup):
    def test_plan_ending_and_ended_reminders_come_once(self):
        h, uid = self.signup()
        now = int(time.time())
        quota.grant_pro(uid, 2, now)
        self.assertEqual(notifications.run_jobs(now)["reminders"], 1)
        self.assertEqual(notifications.run_jobs(now + 60)["reminders"], 0)
        self.assertEqual(self.inbox(h)["items"][0]["title"], "Your Pro ends soon")
        self.assertEqual(notifications.run_jobs(now + 3 * 86400)["reminders"], 1)
        self.assertEqual(self.inbox(h)["items"][0]["title"], "Your Pro has ended")
        self.assertEqual(notifications.run_jobs(now + 3 * 86400 + 60)["reminders"], 0)

    def test_old_inbox_items_are_pruned(self):
        h, uid = self.signup()
        self.send()
        far = int(time.time()) + 91 * 86400
        self.assertEqual(notifications.run_jobs(far)["inbox_pruned"], 1)

    def test_jobs_endpoint_needs_the_key(self):
        self.assertEqual(self.client.post("/v1/admin/jobs/run").status_code, 401)
        r = self.client.post("/v1/admin/jobs/run", headers=ADMIN)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(set(r.json()), {"scheduled_sent", "reminders", "inbox_pruned"})


class PaymentMessageTests(Setup):
    LINK = {"id": "plink_PAY1", "short_url": "https://rzp.io/i/pay1"}

    def sign(self, body):
        return hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()

    def hook(self, name, payload):
        body = json.dumps({"event": name, "payload": payload}).encode()
        return self.client.post("/v1/billing/webhook", content=body, headers={"X-Razorpay-Signature": self.sign(body)})

    def pay(self, headers, plan="monthly", offer_id=None, link_id="plink_PAY1", amount=None, pay_id="pay_1"):
        async def fake_post(path, payload):
            self.payload = payload
            return {"id": link_id, "short_url": f"https://rzp.io/i/{link_id}"}
        body = {"plan": plan, **({"offer_id": offer_id} if offer_id else {})}
        with patch.object(billing, "_rzp_post", fake_post):
            r = self.client.post("/v1/billing/checkout", headers=headers, json=body)
        return r

    def paid_event(self, ref, link_id="plink_PAY1", amount=19900, pay_id="pay_1"):
        async def fake_get(path):
            return {"status": "captured", "amount": amount, "currency": "INR"}
        with patch.object(billing, "_rzp_get", fake_get):
            return self.hook("payment_link.paid", {
                "payment_link": {"entity": {"id": link_id, "reference_id": ref, "status": "paid"}},
                "payment": {"entity": {"id": pay_id, "status": "captured", "amount": amount, "currency": "INR"}}})

    def test_payment_tells_the_person_once(self):
        h, uid = self.signup()
        ref = self.pay(h).json()["ref"]
        self.assertEqual(self.paid_event(ref).json()["result"], "activated")
        self.assertEqual(self.paid_event(ref).json()["result"], "duplicate")
        titles = [i["title"] for i in self.inbox(h)["items"]]
        self.assertEqual(titles.count("Payment received - Pro is on"), 1)

    def test_expired_link_is_marked_and_cannot_overwrite_a_paid_one(self):
        h, uid = self.signup()
        ref = self.pay(h).json()["ref"]
        r = self.hook("payment_link.expired", {"payment_link": {"entity": {"id": "plink_PAY1"}}})
        self.assertEqual(r.json()["result"], "expired")
        rows = self.client.get("/v1/admin/payments?status=expired", headers=ADMIN).json()
        self.assertEqual(rows["total"], 1)
        ref2 = self.pay(h, link_id="plink_PAY2").json()["ref"]
        self.paid_event(ref2, link_id="plink_PAY2", pay_id="pay_2")
        self.assertEqual(self.hook("payment_link.expired", {"payment_link": {"entity": {"id": "plink_PAY2"}}}).json()["result"], "ignored")
        self.assertEqual(quota.snapshot(uid)["plan"], "pro")

    def test_full_refund_takes_the_days_back_once_and_tells_the_person(self):
        h, uid = self.signup()
        ref = self.pay(h).json()["ref"]
        self.paid_event(ref)
        self.assertEqual(quota.snapshot(uid)["plan"], "pro")
        refund = {"refund": {"entity": {"id": "rfnd_1", "payment_id": "pay_1", "amount": 19900}}}
        self.assertEqual(self.hook("refund.processed", refund).json()["result"], "refunded")
        self.assertEqual(quota.snapshot(uid)["plan"], "free")
        self.assertEqual(self.hook("refund.processed", refund).json()["result"], "ignored")
        self.assertIn("Your refund is on its way", [i["title"] for i in self.inbox(h)["items"]])
        self.assertEqual(self.client.get("/v1/admin/payments?status=refunded", headers=ADMIN).json()["total"], 1)

    def test_refund_keeps_days_from_other_payments(self):
        h, uid = self.signup()
        quota.grant_pro(uid, 30)                       # e.g. a gift
        ref = self.pay(h).json()["ref"]
        self.paid_event(ref)
        self.hook("refund.processed", {"refund": {"entity": {"id": "r", "payment_id": "pay_1", "amount": 19900}}})
        self.assertEqual(quota.snapshot(uid)["plan"], "pro")

    def test_partial_refund_changes_nothing(self):
        h, uid = self.signup()
        ref = self.pay(h).json()["ref"]
        self.paid_event(ref)
        r = self.hook("refund.processed", {"refund": {"entity": {"id": "r", "payment_id": "pay_1", "amount": 5000}}})
        self.assertEqual(r.json()["result"], "partial refund noted")
        self.assertEqual(quota.snapshot(uid)["plan"], "pro")


class OfferTests(PaymentMessageTests):
    def offer(self, **fields):
        body = {"title": "Diwali sale", "text": "Pro for less", "badge": "30% OFF", "button_label": "Get Pro", "action": "pro_monthly",
                "price_paise": 9900, **fields}
        r = self.client.post("/v1/admin/offers", headers=ADMIN, json=body)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_admin_creates_the_person_sees_it_and_pays_the_offer_price(self):
        h, uid = self.signup()
        o = self.offer()
        cards = self.client.get("/v1/offers", headers=h).json()["offers"]
        self.assertEqual(len(cards), 1)
        self.assertEqual((cards[0]["price_paise"], cards[0]["original_paise"], cards[0]["plan"]), (9900, 19900, "monthly"))
        r = self.pay(h, offer_id=o["id"])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.payload["amount"], 9900)
        self.assertEqual(r.json()["offer_id"], o["id"])
        self.paid_event(r.json()["ref"], amount=9900)
        self.assertEqual(quota.snapshot(uid)["plan"], "pro")
        # one per person: the card is gone and the checkout refuses
        self.assertEqual(self.client.get("/v1/offers", headers=h).json()["offers"], [])
        self.assertEqual(self.pay(h, offer_id=o["id"], link_id="plink_PAY9").status_code, 409)

    def test_the_server_decides_the_price_not_the_app(self):
        h, _ = self.signup()
        o = self.offer()
        r = self.pay(h, plan="yearly", offer_id=o["id"])
        self.assertEqual(r.status_code, 409)                       # a monthly offer cannot discount the yearly plan
        self.assertEqual(self.pay(h, offer_id="made-up").status_code, 409)

    def test_dates_audience_and_switch(self):
        h, uid = self.signup()
        now = int(time.time())
        self.offer(title="future", starts_at=now + 3600)
        self.offer(title="past", ends_at=now - 10)
        self.offer(title="off", active=False)
        self.offer(title="pro only", audience="pro")
        shown = self.client.get("/v1/offers", headers=h).json()["offers"]
        self.assertEqual(shown, [])
        quota.grant_pro(uid, 30)
        self.assertEqual([c["title"] for c in self.client.get("/v1/offers", headers=h).json()["offers"]], ["pro only"])

    def test_priority_order_and_info_cards_and_link_cards(self):
        h, _ = self.signup()
        self.offer(title="low", priority=1, action="none", price_paise=None)
        self.offer(title="high", priority=9, action="link", link="akzsa://pro", price_paise=None)
        titles = [c["title"] for c in self.client.get("/v1/offers", headers=h).json()["offers"]]
        self.assertEqual(titles, ["high", "low"])

    def test_max_uses(self):
        h1, _ = self.signup("a@example.com", "9876543210")
        h2, _ = self.signup("b@example.com", "9123456780")
        o = self.offer(max_uses=1)
        ref = self.pay(h1, offer_id=o["id"]).json()["ref"]
        self.paid_event(ref, amount=9900)
        self.assertEqual(self.pay(h2, offer_id=o["id"], link_id="plink_PAY2").status_code, 409)
        self.assertEqual(self.client.get("/v1/offers", headers=h2).json()["offers"], [])

    def test_bad_offers_are_refused_with_a_message(self):
        for body in (
            {"title": ""},
            {"title": "x", "action": "link", "link": "http://insecure.example"},
            {"title": "x", "action": "link", "link": "https://ok.example", "price_paise": 100},
            {"title": "x", "action": "pro_monthly", "price_paise": 5},
            {"title": "x", "image_url": "http://insecure.example/a.png"},
            {"title": "x", "starts_at": 200, "ends_at": 100},
        ):
            r = self.client.post("/v1/admin/offers", headers=ADMIN, json=body)
            self.assertEqual(r.status_code, 400, body)
            self.assertTrue(r.json()["detail"])

    def test_edit_keeps_other_fields_and_can_clear_the_price(self):
        o = self.offer()
        r = self.client.put(f"/v1/admin/offers/{o['id']}", headers=ADMIN, json={"badge": "NEW"})
        self.assertEqual((r.json()["badge"], r.json()["price_paise"], r.json()["title"]), ("NEW", 9900, "Diwali sale"))
        r = self.client.put(f"/v1/admin/offers/{o['id']}", headers=ADMIN, json={"price_paise": None})
        self.assertIsNone(r.json()["price_paise"])
        self.assertEqual(self.client.put("/v1/admin/offers/nope", headers=ADMIN, json={"badge": "x"}).status_code, 404)
        self.assertEqual(self.client.delete(f"/v1/admin/offers/{o['id']}", headers=ADMIN).status_code, 200)
        self.assertEqual(self.client.get("/v1/admin/offers", headers=ADMIN).json()["offers"], [])

    def test_offers_need_login(self):
        self.assertEqual(self.client.get("/v1/offers").status_code, 401)


class AdminTests(Setup):
    def test_the_api_does_not_exist_without_a_key_and_locks_out_guessers(self):
        with patch.dict(os.environ, {"AKZSA_ADMIN_KEY": ""}):
            self.assertEqual(self.client.get("/v1/admin/stats", headers=ADMIN).status_code, 404)
        self.assertEqual(self.client.get("/v1/admin/stats").status_code, 401)
        for _ in range(9):
            self.client.get("/v1/admin/stats", headers={"X-Admin-Key": "wrong"})
        self.assertEqual(self.client.get("/v1/admin/stats", headers={"X-Admin-Key": "wrong"}).status_code, 429)
        self.assertEqual(self.client.get("/v1/admin/stats", headers=ADMIN).status_code, 429)     # even the right key, while locked

    def test_users_search_detail_and_plan_changes_are_audited_and_announced(self):
        h, uid = self.signup("meera@example.com", "9876543210")
        self.signup("other@example.com", "9123456780")
        r = self.client.get("/v1/admin/users?q=MEERA", headers=ADMIN).json()
        self.assertEqual((r["total"], r["users"][0]["email"]), (1, "meera@example.com"))
        self.assertNotIn("password_hash", json.dumps(r))
        self.assertEqual(self.client.get("/v1/admin/users?q=%25", headers=ADMIN).json()["total"], 0)       # a literal %, not a wildcard
        self.assertEqual(self.client.post(f"/v1/admin/users/{uid}/plan", headers=ADMIN, json={"plan": "pro", "days": 10}).status_code, 422)  # a reason is required
        r = self.client.post(f"/v1/admin/users/{uid}/plan", headers=ADMIN, json={"plan": "pro", "days": 10, "reason": "support gift"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(quota.snapshot(uid)["plan"], "pro")
        self.assertEqual(self.client.get("/v1/admin/users?plan=pro", headers=ADMIN).json()["total"], 1)
        self.assertEqual(self.client.get("/v1/admin/users?plan=free", headers=ADMIN).json()["total"], 1)
        self.assertIn("Pro added to your account", [i["title"] for i in self.inbox(h)["items"]])
        self.client.post(f"/v1/admin/users/{uid}/plan", headers=ADMIN, json={"plan": "free", "reason": "chargeback"})
        self.assertEqual(quota.snapshot(uid)["plan"], "free")
        actions = [a["action"] for a in self.client.get("/v1/admin/audit", headers=ADMIN).json()["audit"]]
        self.assertEqual(actions[:2], ["plan.revoke", "plan.grant"])
        detail = self.client.get(f"/v1/admin/users/{uid}", headers=ADMIN).json()
        self.assertEqual(detail["user"]["email"], "meera@example.com")
        self.assertIn("limits", detail["usage"])
        self.assertEqual(self.client.get("/v1/admin/users/nope", headers=ADMIN).status_code, 404)

    def test_delete_user(self):
        h, uid = self.signup()
        self.assertEqual(self.client.delete(f"/v1/admin/users/{uid}", headers=ADMIN).status_code, 200)
        self.assertEqual(self.client.get(f"/v1/admin/users/{uid}", headers=ADMIN).status_code, 404)
        self.assertEqual(self.client.delete(f"/v1/admin/users/{uid}", headers=ADMIN).status_code, 404)

    def test_stats_numbers(self):
        h1, u1 = self.signup("a@example.com", "9876543210")
        self.signup("b@example.com", "9123456780")
        quota.grant_pro(u1, 30)
        self.device(h1, "s")
        s = self.client.get("/v1/admin/stats", headers=ADMIN).json()
        self.assertEqual((s["users"]["total"], s["users"]["pro"], s["users"]["free"], s["users"]["new_today"]), (2, 1, 1, 2))
        self.assertEqual(s["users"]["with_push_device"], 1)
        self.assertEqual(s["revenue_paise"]["today"], 0)
        self.assertTrue(s["push_configured"] and s["payments_configured"])

    def test_prices_and_limits_can_be_changed_without_a_deploy(self):
        h, uid = self.signup()
        before = self.client.get("/v1/usage", headers=h).json()
        self.assertEqual(before["prices"]["monthly"]["amount_paise"], 19900)
        r = self.client.put("/v1/admin/settings", headers=ADMIN, json={"name": "AKZSA_PRICE_MONTHLY_PAISE", "value": 24900})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["settings"]["AKZSA_PRICE_MONTHLY_PAISE"]["source"], "admin")
        self.assertEqual(self.client.get("/v1/usage", headers=h).json()["prices"]["monthly"]["amount_paise"], 24900)
        self.client.put("/v1/admin/settings", headers=ADMIN, json={"name": "AKZSA_FREE_TOOLS", "value": 7})
        self.assertEqual(self.client.get("/v1/usage", headers=h).json()["limits"]["tools"], 7)
        # back to the environment value
        self.client.put("/v1/admin/settings", headers=ADMIN, json={"name": "AKZSA_FREE_TOOLS", "value": None})
        self.assertEqual(self.client.get("/v1/usage", headers=h).json()["limits"]["tools"], 3)       # the test environment sets 3
        for bad in ({"name": "AKZSA_PRICE_MONTHLY_PAISE", "value": 5}, {"name": "AKZSA_ADMIN_KEY", "value": 1}, {"name": "PATH", "value": 1}):
            self.assertEqual(self.client.put("/v1/admin/settings", headers=ADMIN, json=bad).status_code, 400)

    def test_payments_list_filter(self):
        self.assertEqual(self.client.get("/v1/admin/payments?status=bogus", headers=ADMIN).status_code, 400)
        self.assertEqual(self.client.get("/v1/admin/payments", headers=ADMIN).json(), {"total": 0, "payments": []})


if __name__ == "__main__":
    unittest.main()
