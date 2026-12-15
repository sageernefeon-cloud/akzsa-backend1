# Notifications, offers and the admin API

All admin endpoints are under `/v1/admin` and need the header `X-Admin-Key: <AKZSA_ADMIN_KEY>` (at least 24 characters).
Without that variable the whole admin API answers 404. Ten wrong keys from one IP in 15 minutes lock that IP out for the
rest of the window (even the right key is refused while locked). Every change is written to the audit log.

The admin website (next stage) is a screen over these endpoints.

## What the app calls (signed-in person)

| Method | Path | What it does |
|---|---|---|
| GET | `/v1/notifications?limit=30&before=<created_at>` | Inbox, newest first, plus `unread` count |
| GET | `/v1/notifications/unread-count` | Number for the bell badge |
| POST | `/v1/notifications/read` | `{"ids":[...]}` or `{"all":true}` |
| DELETE | `/v1/notifications/{id}` | Remove one item |
| GET / PUT | `/v1/notifications/prefs` | `{"offers_news": true/false}` the "offers and news" switch |
| GET | `/v1/offers` | Active offer cards for this person, best first |
| POST | `/v1/auth/devices` | Now also takes `"app_version": "3.11.0"`. First device registered = one welcome message |
| POST | `/v1/billing/checkout` | `{"plan":"monthly","offer_id":"..."}`; the server re-checks the offer and sets the price |

### Push payload (for the Android side)
Every push carries `data`: `type` (`account`, `news` or `offer`), `notification_id`, and `link` when there is one.
The notification channel is `akzsa_account` (payments, plan) or `akzsa_offers` (news, offers). The app must create both
channels. `link` is `https://...` or an in-app screen: `akzsa://pro`, `akzsa://offers`, `akzsa://inbox`.
News and offers respect the person's switch. Account messages always arrive.

## Admin endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/stats` | Users (total, Pro, free, new, active), revenue today / month / all time, payments by state |
| GET | `/users?q=&plan=pro\|free&limit=&offset=` | Search by email, name or phone |
| GET | `/users/{id}` | Detail: devices and app versions, payments, usage today, unread, switch |
| POST | `/users/{id}/plan` | `{"plan":"pro","days":30,"reason":"..."}` or `{"plan":"free","reason":"..."}`. Reason is required. The person gets an inbox message |
| DELETE | `/users/{id}` | Delete the account and its data |
| GET | `/payments?status=created\|paid\|expired\|cancelled\|refunded` | Payment list |
| POST | `/notifications` | Create. `audience`: `all`, `free`, `pro`, `pro_expiring` (value = days), `user` (value = email or id). `when`: `now`, `schedule` (+ `scheduled_at` epoch seconds) or `draft` |
| POST | `/notifications/audience-count` | How many people a message would reach |
| GET | `/notifications`, `/notifications/{id}` | History with `target_count` and `pushed_count` |
| POST | `/notifications/{id}/send`, `/notifications/{id}/cancel` | Send a draft now / cancel a draft or scheduled one |
| GET POST PUT DELETE | `/offers`, `/offers/{id}` | Offer cards |
| GET / PUT | `/settings` | Prices and daily limits. `{"name":"AKZSA_PRICE_MONTHLY_PAISE","value":24900}`; `value: null` goes back to the server's environment value |
| POST | `/jobs/run` | Cron endpoint: sends due scheduled messages and plan reminders |
| GET | `/audit` | Who changed what |

Group messages can only be `news` or `offer`; `account` messages go to one person. A message to everyone is stored in each
person's inbox first, then pushed, so people without push still see it.

### Offer cards
Fields: `title`, `text`, `image_url` (https), `badge`, `button_label`, `action` (`pro_monthly`, `pro_yearly`, `link`, `none`),
`link`, `price_paise` (only for a Pro action), `starts_at`, `ends_at`, `audience` (`all`, `free`, `pro`), `priority`
(higher first), `active`, `one_per_user` (default true), `max_uses`.
The app shows the card. At checkout the server looks the offer up again and applies price, dates, audience and limits.
An offer that is no longer valid is refused with 409 (never silently charged at full price).

### Payments and refunds
Razorpay events handled: `payment_link.paid`, `payment_link.expired`, `payment_link.cancelled`, `refund.processed`.
In the Razorpay dashboard, tick those events on the webhook. A full refund marks the payment `refunded` and takes back
the days that payment gave (switch off with `AKZSA_REFUND_REVOKES_PRO=false`). A partial refund is only noted.

## Timer (scheduled messages and reminders)
`AKZSA_SCHEDULER=true` (default in production) runs the jobs every 5 minutes inside the server.
If your host sleeps when idle, also call this every 5 minutes from any cron service (GitHub Actions, cron-job.org, Render cron):

    curl -X POST https://api.nefeon.site/v1/admin/jobs/run -H "X-Admin-Key: $AKZSA_ADMIN_KEY"

Running both is safe: every message is claimed once.
Automatic messages: welcome (first device), payment received, plan ending in 3 days, plan ended, plan changed by support,
refund. Inbox items older than 90 days are removed.
