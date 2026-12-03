# Running ResonanceForge as a hosted SaaS

> **Status: not live.** No hosting account, domain or live Stripe account is
> connected to this repo. Stripe is only exercised in tests (signed test payloads and
> a mocked API client). `docker-compose.yml`, `fly.toml` and `deploy/aws/` are written
> and checked for shape, but none of them has been run against a real host from this
> repo. This page is the checklist for doing that.

## What you are deploying

- One FastAPI container (the repo `Dockerfile`), serving the landing page `/`, the
  workspace `/app`, `/login`, `/signup`, `/invite`, and the JSON API.
- PostgreSQL 16 for orgs, users, memberships, invites, API keys, assessments,
  documents, usage events and processed Stripe webhook ids. Schema is managed by
  Alembic (`alembic/versions/`). See [multitenancy.md](multitenancy.md).
- Stripe Checkout + Customer Portal for paid plans, and a webhook endpoint at
  `POST /api/webhooks/stripe`. See [billing.md](billing.md).
- An LLM provider: Groq (`GROQ_API_KEY`) or Bedrock (`LLM_PROVIDER=bedrock`).

## Environment

| Variable | Required in production | Notes |
|----------|------------------------|-------|
| `ENV` | yes, `production` | Turns on the startup guard and HSTS, uses `rf_live_` API key prefix, turns off anonymous demo access |
| `DATABASE_URL` | yes | `postgresql://user:pass@host:5432/db` (`postgres://` is accepted and rewritten for psycopg). Add `?sslmode=require` for managed databases. |
| `JWT_SECRET` | yes | 32+ random bytes, e.g. `python -c 'import secrets;print(secrets.token_urlsafe(48))'`. Rotating it signs everyone out. |
| `APP_BASE_URL` | yes | Public `https://` origin. Used for invite links and Stripe return URLs. |
| `GROQ_API_KEY` | with `LLM_PROVIDER=groq` | Or `BEDROCK_MODEL_ID` + `AWS_REGION` for Bedrock |
| `STRIPE_SECRET_KEY` | for paid plans | `sk_test_...` first, `sk_live_...` when you go live. Empty = billing endpoints return 503 and orgs stay on their current plan. |
| `STRIPE_WEBHOOK_SECRET` | for paid plans | `whsec_...` of the endpoint you create below |
| `STRIPE_PRICE_PRO` / `STRIPE_PRICE_TEAM` | for paid plans | Recurring monthly Price ids (`price_...`) for $49 and $199 |
| `DEMO_ENABLED` | no (default `true`) | `false` hides the shared demo workspace. When `true` in production, `DEMO_TOKEN` is required. |
| `DEMO_TOKEN` | if `DEMO_ENABLED=true` | Shared secret for the `X-Demo-Token` demo workspace |
| `RUN_MIGRATIONS` | no | `true` runs `alembic upgrade head` in the entrypoint before the server starts. The app also migrates on startup under a Postgres advisory lock. |
| `TRUSTED_PROXY` / `TRUSTED_PROXY_HOP` | behind a proxy | `first` on Fly/Railway, `last` behind an AWS ALB |
| `AUTH_RATE_LIMIT_PER_15MIN` | no (default 30) | Sign-in / sign-up attempts per IP |

Never commit any of these. `.env` is git-ignored; use the platform's secret store.

## 1. Run it locally with Postgres

```bash
cp .env.example .env        # set GROQ_API_KEY; leave STRIPE_* empty for now
docker compose up --build   # app on http://localhost:8000, Postgres 16 in a volume
```

The app container waits for the database health check, runs `alembic upgrade head`,
then starts. Open `/signup`, create a workspace, run an assessment. Without Stripe
keys the Billing tab shows the plan and usage but Upgrade answers 503.

Without Docker: start any Postgres 16, set `DATABASE_URL`, `make dev`.

## 2. Stripe (test mode first)

1. In the Stripe dashboard (test mode), create a product "ResonanceForge Pro" with a
   recurring monthly price of $49, and "ResonanceForge Team" at $199. Copy the two
   `price_...` ids into `STRIPE_PRICE_PRO` / `STRIPE_PRICE_TEAM`.
2. Copy the test secret key into `STRIPE_SECRET_KEY`.
3. Turn on the Customer Portal (Settings → Billing → Customer portal) and allow
   plan switching between the two prices and cancellation.
4. Add a webhook endpoint `https://<APP_BASE_URL>/api/webhooks/stripe` with events
   `checkout.session.completed`, `customer.subscription.created`,
   `customer.subscription.updated`, `customer.subscription.deleted`,
   `invoice.payment_failed`. Copy its signing secret into `STRIPE_WEBHOOK_SECRET`.
   Locally: `stripe listen --forward-to localhost:8000/api/webhooks/stripe`.
5. Sign up, open Settings → Billing & Usage → Upgrade, pay with `4242 4242 4242 4242`,
   and check that the plan badge changes after the webhook arrives.

Going live is the same steps in live mode with `sk_live_...`, new live price ids and
a new live webhook secret.

## 3. Host it

Pick one:

- **Fly.io** — [fly.toml](../fly.toml). `fly launch --no-deploy`, `fly postgres create`
  and `fly postgres attach` (sets `DATABASE_URL`), `fly secrets set JWT_SECRET=...
  GROQ_API_KEY=... STRIPE_SECRET_KEY=... STRIPE_WEBHOOK_SECRET=...
  STRIPE_PRICE_PRO=... STRIPE_PRICE_TEAM=...`, set `APP_BASE_URL` in `fly.toml`,
  then `fly deploy`. Migrations run as the release command.
- **AWS ECS Fargate + RDS** — [deploy-aws.md](deploy-aws.md) and
  [deploy/aws/](../deploy/aws/README.md). Step 2b creates the RDS instance and the
  `DATABASE_URL`, `JWT_SECRET`, `STRIPE_SECRET_KEY` and `STRIPE_WEBHOOK_SECRET`
  secrets. The task runs with `RUN_MIGRATIONS=true`.
- **Any container host** — run the image with the variables above and
  `RUN_MIGRATIONS=true`, put TLS in front of it, and point the Stripe webhook at it.

## 4. Before taking money

These are not done in the code and you should decide on them first:

- **Transactional email.** Invites return a link in the API/UI; nothing is emailed.
  Password reset and email verification do not exist yet.
- **Terms of service, privacy policy, refund policy** pages, and Stripe Tax if you
  sell where it applies.
- **Backups.** Turn on automated Postgres backups (RDS: `--backup-retention-period`;
  Fly: `fly postgres` snapshots) and test a restore.
- **More than one instance.** Data is in Postgres, but the request and auth rate
  limiters are in memory per instance. Fine for one instance; put them in Redis or at
  the edge before scaling out.
- **Monitoring.** `/health` reports `db_ok`. Add alerting on it and on 5xx rates.

## Known gaps

- Quota checks read usage then insert; two concurrent runs at the limit can both pass.
- Webhook events are deduplicated by id but not reordered; an older
  `customer.subscription.updated` arriving late can overwrite a newer one.
- Logout clears the cookie; issued bearer tokens stay valid until they expire
  (`JWT_TTL_HOURS`) unless the password is changed.
- No SSO/SAML, no audit log, no per-org data export.
