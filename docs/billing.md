# Billing, plans and quotas

## Plans (`app/billing.py`)

| Plan | Price | Assessments / month | Seats | Docs / assessment | API keys |
|------|------:|--------------------:|------:|------------------:|----------|
| Free | $0 | 3 | 1 | 2 | No |
| Pro | $49 / mo (`STRIPE_PRICE_PRO`) | 25 | 5 | 5 | Yes |
| Team | $199 / mo (`STRIPE_PRICE_TEAM`) | 150 | 25 | 10 | Yes |

The catalog is the source of truth. On every plan change, the organization's
`plan_tier`, `monthly_assessment_limit` and `seat_limit` columns are rewritten from it.
That means a one-off limit can be raised for a single org directly in the database
without a deploy. `GET /api/billing/plans` is public and serves the pricing page.

## Enforcement

| Limit | Where | Response |
|-------|-------|----------|
| Monthly assessments | `POST /assess`, `POST /api/assessments/stream`, before any LLM call | `402 {"detail": {"error": "quota_exceeded", "limit", "used", "plan", "upgrade_url"}}` |
| Seats (members + pending invites) | `POST /api/orgs/{id}/invites`; members only at accept time | `402 seat_limit` |
| Documents per assessment | `POST /api/documents` | `402 doc_limit` |
| API keys | `POST /api/orgs/{id}/api-keys` on Free | `402 api_keys_unavailable` |

- **Metering.** Each run writes a `usage_events` row (`assessment.run`). The quota
  counts rows in the current UTC calendar month. A run that fails, whether from a model
  error or a stream error, has its usage row deleted, so failures aren't billed.
- **Known gap.** The quota check and the usage insert aren't one atomic step, so two
  runs started at the same moment can go one over the limit.
- **Demo workspace.** Runs through `X-Demo-Token` skip the plan limits and keep the
  original per-IP rate limit and `RAG_MAX_FILES`. The demo workspace can't buy a plan.
- **`past_due`.** Access is kept while Stripe retries the card (a grace period).
  `canceled`, `unpaid` and `incomplete_expired` drop the org to Free. Its data is kept,
  and only the limits change.

## Stripe

Every Stripe call goes through `app/stripe_gateway.py`, using the official SDK with a
per-call API key. Whether you're in test or live mode depends only on the key
(`sk_test_...` / `sk_live_...`).

| Route | Who | What |
|-------|-----|------|
| `GET /api/orgs/{id}/billing` | viewer+ | Plan, usage this month, seats, subscription status, `can_manage` |
| `POST /api/orgs/{id}/billing/checkout` `{plan: "pro" \| "team"}` | owner | Creates the Stripe customer once, then returns a Checkout Session URL. Returns 409 if a subscription already exists, because plan changes go through the portal |
| `POST /api/orgs/{id}/billing/portal` | owner | Billing Portal URL (change plan, card, invoices, cancel) |
| `POST /api/webhooks/stripe` | Stripe | Signature-verified webhook |

Without `STRIPE_SECRET_KEY`, checkout and portal return 503. Without
`STRIPE_WEBHOOK_SECRET`, the webhook returns 503.

### Webhooks

- **Verification.** `stripe.Webhook.construct_event` checks the HMAC-SHA256 signature
  with a 5-minute timestamp tolerance. A bad, stale or missing signature gets a 400.
- **Idempotency.** The event id goes into `stripe_webhook_events` in the same
  transaction as the state change. A replayed event returns `{"duplicate": true}` and
  changes nothing. If processing fails, the transaction rolls back and Stripe retries.
- **Events handled:**

| Event | Effect |
|-------|--------|
| `checkout.session.completed` | Stores the customer and subscription ids, applies the plan from session metadata, status `active` |
| `customer.subscription.updated` (and `.created`) | Maps the price id to Pro or Team, stores the status, and drops to Free on ended statuses |
| `customer.subscription.deleted` | Free, status `canceled`, subscription id cleared (the customer id is kept) |
| `invoice.payment_failed` | Status `past_due` |

- **How the org is found.** By our own `org_id` metadata, then the stored subscription
  id, then the stored customer id. Unknown orgs are acknowledged and ignored.
- **Event order.** Events are applied in arrival order. Stripe doesn't guarantee
  ordering, so if that ever matters, the next step is to re-fetch the subscription from
  Stripe in the `subscription.updated` handler.

### Status

Tested with mocked Stripe API calls. Webhook signatures are checked with the real SDK
verifier against locally signed payloads. **No live or test-mode Stripe account is
connected yet.** `docs/deploy-saas.md` has the go-live steps.
