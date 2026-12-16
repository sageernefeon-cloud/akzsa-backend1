# Google Play subscriptions (backend)

AKZSA Pro is sold in the Android app through Google Play Billing. Google takes the payment, keeps its service fee and pays
the rest to your Play Console merchant account (monthly payout cycle). This server never sees card or UPI details and never
trusts the phone: every purchase is checked with the Google Play Developer API.

Razorpay stays in the backend for the website and for old app versions. Once the Play app is live, set
`AKZSA_RAZORPAY_CHECKOUT=false` so the old in-app checkout stops (it then answers HTTP 410).

## 1. Play Console: the product

1. Monetize > Products > Subscriptions > create a subscription with the id `akzsa_pro` (or choose your own and set `AKZSA_PLAY_PRODUCT_ID`).
2. Add two base plans: `monthly` (renews every month) and `yearly` (renews every year). Set the INR prices there. Prices now live in
   Play Console, not in the server settings. Use other base plan ids if you like and set `AKZSA_PLAY_BASE_PLAN_MONTHLY` / `_YEARLY`.
3. Optional: add offers (for example `festive-40`, a discounted first period) to a base plan. Copy the offer id and the base plan id
   into the offer card in the admin panel (`play_offer_id`, `play_base_plan_id`). Eligibility rules (new customers only, and so on)
   are enforced by Google.
4. Activate the base plans. The subscription only works for an app version that is uploaded to a Play track (internal testing is enough).

## 2. Let the server read purchases (service account)

1. Google Cloud Console: pick or create a project, enable "Google Play Android Developer API".
2. IAM > Service accounts > create one, then Keys > Add key > JSON. Keep the file private.
3. Play Console > Users and permissions (older screens: Setup > API access): invite the service account's e-mail and give it
   "View financial data" and "Manage orders and subscriptions". The menu names change now and then; the idea is
   "this service account may read and acknowledge subscriptions for this app".
4. Put the JSON (or its base64) in `GOOGLE_PLAY_SERVICE_ACCOUNT_JSON` on the server. Linux/macOS: `base64 -w0 key.json`.
   PowerShell: `[Convert]::ToBase64String([IO.File]::ReadAllBytes("key.json"))`.

Access can take a little while to start working after you grant it.

## 3. Real-time developer notifications (renewals, cancel, expiry, refunds)

1. Google Cloud: Pub/Sub > Topics > create a topic, for example `akzsa-play`.
2. Give `google-play-developer-notifications@system.gserviceaccount.com` the "Pub/Sub Publisher" role on that topic.
3. Create a Push subscription on the topic with the endpoint
   `https://api.nefeon.site/v1/billing/play/rtdn?token=<AKZSA_PLAY_RTDN_SECRET>`
   (use a long random secret, at least 24 characters, and set the same value on the server).
4. Play Console > Monetize > Monetization setup > Real-time developer notifications: enter the topic name, save, and press
   "Send test notification". The server logs "Play test notification received".

The notification only says which purchase changed. The server then reads that purchase from Google, so a forged message can
not give anybody Pro. If Google cannot be reached the server answers 503 and Pub/Sub retries by itself.

## 4. Server settings

| Setting | Default | Meaning |
|---|---|---|
| `GOOGLE_PLAY_SERVICE_ACCOUNT_JSON` | (empty = Play billing off) | Service account key, JSON or base64 JSON |
| `GOOGLE_PLAY_SERVICE_ACCOUNT_FILE` | | Alternative: path to the key file |
| `AKZSA_PLAY_PACKAGE` | `com.nefeon.akzsa` | The app's package name |
| `AKZSA_PLAY_PRODUCT_ID` | `akzsa_pro` | The subscription product id |
| `AKZSA_PLAY_BASE_PLAN_MONTHLY` / `_YEARLY` | `monthly` / `yearly` | Base plan ids |
| `AKZSA_PLAY_RTDN_SECRET` | (empty = notification endpoint off) | Secret in the Pub/Sub push URL |
| `AKZSA_PLAY_ALLOW_TEST` | `true` | Let Play licence-tester purchases give Pro. Set `false` for production if you like |
| `AKZSA_RAZORPAY_CHECKOUT` | `true` | `false` stops the old in-app Razorpay checkout |

## 5. What the app calls

- `GET /v1/billing/plans` and `GET /v1/usage` now include `play`:
  `{"available": true, "package": "...", "product_id": "akzsa_pro", "base_plans": {"monthly": "monthly", "yearly": "yearly"}}`.
  The app shows the prices that Google Play Billing returns, never a price from this server.
- Start the purchase with `setObfuscatedAccountId(<the person's AKZSA user id>)`. This is what lets the server give Pro even when the
  phone dies before it can report the purchase, and what stops somebody else claiming the same purchase.
- `POST /v1/billing/play/verify` with `{"product_id": "akzsa_pro", "purchase_token": "..."}` (signed-in person).
  Answers `{"ok": true, "pro": true, "expires_at": 1790000000, "state": "SUBSCRIPTION_STATE_ACTIVE", "auto_renew": true}`.
  Errors: 400 not our product or unknown token, 403 the purchase belongs to another account, 429 too many tries,
  502 Google not reachable (the app should try again later), 503 Play billing is not switched on.
- Call verify after every purchase result, and again on every app start for each purchase `queryPurchasesAsync` returns.
  It is safe to call repeatedly. The server acknowledges the purchase; the app may also acknowledge (Google refunds
  purchases that are not acknowledged within 3 days).
- Offer cards from `GET /v1/offers` now carry `play_offer_id` and `play_base_plan_id`. When they are set, the app launches that Play
  offer and shows Play's price. `price_paise` is empty for such cards. A Play-only offer can not be bought through Razorpay.

## 6. How Pro time works

- For a Play subscription, Google's expiry time is the truth. Renewals, a cancel (access stays until the paid time ends),
  grace period (access stays) and account hold or expiry (access ends) all come from Google.
- Pro time that did not come from Play (Razorpay, admin gifts) is kept. Pro lasts until the later of "Google's expiry" and
  "the other time". A refund of the Play purchase takes back only the Play part.
- Each Google order becomes one row in the payments list (`provider = google_play`). For discounted first periods the amount shown is the
  plan's normal price, and a licence-tester purchase is recorded with amount 0, so treat revenue figures as approximate.
  Your real income is in Play Console reports.
- Refunds are done in Play Console. Google tells the server and the person gets "Your refund is on its way".

## 7. Good to know

- Deleting an AKZSA account does not cancel the Google subscription. The app must tell the person to cancel in Google Play first
  (Play Store > Payments and subscriptions > Subscriptions). Later notifications for a deleted account are ignored.
- Purchase tokens stay valid for about 60 days after a subscription expires. Older tokens can not be re-checked.
- Prepaid (non-renewing) base plans use the same fields and should work, but this code was only tested with auto-renewing plans.
- Test with licence testers (Play Console > Settings > License testing) on an internal testing track. Test subscriptions
  renew quickly, which is handy for trying renewals and expiry.
