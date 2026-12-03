# ResonanceForge

[![CI](https://github.com/sai0610-red/ResonanceForge1/actions/workflows/ci.yml/badge.svg)](https://github.com/sai0610-red/ResonanceForge1/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-navy.svg)](LICENSE)

Assess whether a team is ready to put agents on **one** workflow, then produce a leadership 1-pager and a starter LangGraph scaffold.

> Demo. Generated code is a scaffold. Not a production certification.

A 30-second walkthrough belongs at [`docs/screenshots/demo.gif`](docs/screenshots/README.md). Until one is added, run the [Red River Components](docs/demo-case.md) case locally (~30–40 seconds after startup).

You describe a situation and answer a fixed 15-question checklist across three **readiness dimensions**: ACCESS (data, APIs, integrations), ADAPT (strategy, sponsorship, budget), and ADOPT (security, observability, human review, evals, ownership). Four agents then run in order: Diagnostician, Architect, Code Generator, Critic.

It runs as a multi-tenant web app: sign up, create a workspace (org), invite your team with roles, keep a private assessment history, create API keys, and upgrade from Free to Pro or Team through Stripe. A shared demo workspace stays available behind `X-Demo-Token`. See [Multi-tenant SaaS](#multi-tenant-saas).

Optionally, upload the customer's own documents (SOPs, system notes; `.txt`, `.md`, `.pdf`). The Architect gets the most relevant passages, cites them as `[D1:C2]`, and the report adds an **Evidence** section. Citations that do not match a retrieved passage are removed. See [docs/rag.md](docs/rag.md).

## Quick start

```bash
cp .env.example .env          # set GROQ_API_KEY, and optionally DEMO_TOKEN
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
make dev                      # http://127.0.0.1:8000
```

Open `/` for the landing page, `/signup` to create a workspace, or `/app` for the workspace (in development without `DEMO_TOKEN` it opens the demo workspace anonymously). To rerun the fictional demo case:

```bash
curl -N -X POST http://127.0.0.1:8000/api/assessments/stream \
  -H "Content-Type: application/json" \
  -H "X-Demo-Token: $DEMO_TOKEN" \
  --data @docs/red-river-intake.json
```

Docker with Postgres 16: `docker compose up --build` (runs migrations on start). Single container on SQLite: `make docker`. Tests: `make test`. Lint: `make lint`. Evals: `make eval`.

## Examples

The fictional [Red River Components](docs/demo-case.md) case is the primary demo. [`docs/examples/`](docs/examples/README.md) adds three outside-in runs on real Dallas–Fort Worth manufacturers (Ennis, Parker Food Group, Optex Systems). They are built only from public information, with assumed checklist answers, and are not affiliated with or reviewed by those companies.

## Architecture

```mermaid
flowchart LR
    UI["Static UI / curl"] --> API["FastAPI"]
    API --> Check{"15-question checklist complete?"}
    Check -->|yes| Rubric["Deterministic rubric<br/>ACCESS / ADAPT / ADOPT"]
    Check -->|no| DiagLLM["Diagnostician LLM"]
    Rubric --> Arch["Architect"]
    DiagLLM --> Arch
    Docs["Optional customer docs<br/>BM25 top-k passages"] -.-> DiagLLM
    Docs -.-> Arch
    Arch --> Cite["Citation validator<br/>drop unknown [D:C]"]
    Arch --> Code["Code Generator"]
    Code --> Compile["ast.parse + compile<br/>never exec"]
    Compile --> Critic["Critic"]
    Critic --> Out["1-pager, share page /r/id, pilot.zip"]
    API --> DB[(SQLite WAL under DATA_DIR)]
```

| Stage | What it does |
|-------|----------------|
| Diagnostician | Scores ACCESS / ADAPT / ADOPT (1–10), names gaps, overall Low / Medium / High. Skips the LLM when all 15 answers are present (`app/rubric/checklist.py`). |
| Architect | Agent roles, a high-level flow, estimated complexity. With documents attached, grounded in retrieved passages and cited `[D1:C2]`. |
| Code Generator | A LangGraph Python scaffold (`StateGraph`, `.compile()`). |
| Critic | Risks, recommendations, a go / no-go verdict: Ready for pilot, Needs work, or Not ready. |

The LangGraph path is `app/graphs/resonance_graph.py`. The SSE endpoint (`POST /api/assessments/stream`) runs the same four agents, in the same order, and passes the checklist gap summary into the later agents. LLM: Groq by default (`openai/gpt-oss-120b`), or Amazon Bedrock with `LLM_PROVIDER=bedrock` (Converse API, default `openai.gpt-oss-120b-1:0`, so the same open-weight model). Calls have a timeout and retry with exponential backoff, and rate limits are handled the same way on both providers.

Outputs: a leadership 1-pager, a share page at `/r/{id}`, a `scaffold_check` PASS/FAIL badge (`ast.parse` + `compile`, **never executed**), and `GET /api/assessments/{id}/pilot.zip` (Dockerfile, smoke tests, `WHAT_BREAKS_FIRST.md`).

## Multi-tenant SaaS

| Layer | What it does | Docs |
|-------|--------------|------|
| Data | SQLAlchemy 2 + Alembic. PostgreSQL in production (`DATABASE_URL`), SQLite in WAL mode for dev and tests. Every assessment, document set and usage event has an `org_id`; queries are always scoped by it, and another org's ids return 404. | [docs/multitenancy.md](docs/multitenancy.md) |
| Auth | Email/password (scrypt), JWT in an HttpOnly cookie or `Authorization: Bearer`, orgs with `owner` / `admin` / `member` / `viewer` roles, invite links, hashed org API keys (`X-API-Key`). Active org via `X-Org-Id`. | [docs/auth.md](docs/auth.md) |
| Billing | Free ($0, 3 assessments/month, 1 seat), Pro ($49, 25/month, 5 seats), Team ($199, 150/month, 25 seats). Over-quota returns **402** with `upgrade_url`. Stripe Checkout, Customer Portal, signed and idempotent webhooks. Failed runs are not counted. | [docs/billing.md](docs/billing.md) |
| UI | Landing + pricing (`/`), sign up / sign in / accept invite, workspace (`/app`) with org switcher, plan badge, usage bar, history, uploads and a public/private share toggle, plus Settings: Team & Invites, API Keys (shown once), Billing & Usage. | — |
| Deploy | `docker-compose.yml` (app + Postgres 16), Fly (`release_command` migrations), ECS Fargate + RDS templates. | [docs/deploy-saas.md](docs/deploy-saas.md) |

**Not live yet.** No hosting or live Stripe account is connected; Stripe is exercised with signed test payloads and a mocked client. [docs/deploy-saas.md](docs/deploy-saas.md) lists the variables and steps to go live, and what is still missing (transactional email, password reset, legal pages).

## Configuration

Copy `.env.example` to `.env`. Never commit `.env`.

| Variable | Default | Purpose |
|----------|---------|---------|
| `LLM_PROVIDER` | `groq` | `groq` or `bedrock`. Unknown values fail at startup. |
| `GROQ_API_KEY` | *(empty)* | Groq API key. Required in production when `LLM_PROVIDER=groq`. |
| `BEDROCK_MODEL_ID` | `openai.gpt-oss-120b-1:0` | Bedrock model or inference-profile id (`LLM_PROVIDER=bedrock`) |
| `AWS_REGION` | `us-west-2` | Bedrock region. Credentials come from the default AWS chain (task role, profile), never from this app's settings. |
| `GROQ_MODEL` | `openai/gpt-oss-120b` | Model id |
| `TEMPERATURE` | `0.2` | LLM temperature |
| `DATABASE_URL` | *(empty)* | PostgreSQL URL. Empty = SQLite at `DATA_DIR/resonanceforge.db`. |
| `JWT_SECRET` | *(empty)* | Signs session tokens. Required in production; a fixed dev secret is used otherwise. |
| `JWT_TTL_HOURS` / `INVITE_TTL_DAYS` | `12` / `7` | Session and invite lifetimes |
| `APP_BASE_URL` | `http://localhost:8000` | Public origin for invite links and Stripe return URLs |
| `STRIPE_SECRET_KEY` / `STRIPE_WEBHOOK_SECRET` | *(empty)* | Stripe API key and webhook signing secret. Empty = billing endpoints return 503. |
| `STRIPE_PRICE_PRO` / `STRIPE_PRICE_TEAM` | *(empty)* | Stripe Price ids for the paid plans |
| `RUN_MIGRATIONS` | `false` | Container only: `alembic upgrade head` before the server starts |
| `DEMO_ENABLED` | `true` | Shared demo workspace on/off |
| `DEMO_TOKEN` | *(empty)* | Gates the demo workspace (`X-Demo-Token`). Required in production while `DEMO_ENABLED=true`. |
| `ALLOW_ANONYMOUS_DEMO` | `true` | Development only: no credentials and no `DEMO_TOKEN` = demo workspace. Always off in production. |
| `RATE_LIMIT_PER_HOUR` | `5` | Assessments per client IP per hour |
| `MAX_SITUATION_CHARS` | `4000` | Max situation length (422 if over) |
| `DATA_DIR` | `./data` | SQLite DB (when `DATABASE_URL` is empty) + `pilots/` |
| `LOG_LEVEL` | `INFO` | Log level |
| `LOG_FORMAT` | `json` | `json` or `text` |
| `ENV` | `development` | `production` refuses to start without `JWT_SECRET`, `DEMO_TOKEN` (while the demo is enabled) and the provider's settings (`GROQ_API_KEY` for Groq) |
| `TRUSTED_PROXY` | `false` | When `true`, rate limiting uses an `X-Forwarded-For` hop. Leave `false` unless you sit behind Fly, Railway, or an AWS ALB. |
| `TRUSTED_PROXY_HOP` | `first` | `first` for Fly/Railway (they overwrite the header), `last` behind an AWS ALB (it appends) |
| `CORS_ORIGINS` | *(empty)* | Comma-separated origins. Empty = same-origin only. |
| `LLM_TIMEOUT_SECONDS` | `60` | Per-call timeout |
| `LLM_MAX_RETRIES` | `2` | Retries after the first attempt, with backoff |
| `LLM_RETRY_BACKOFF_SECONDS` | `1` | Initial backoff (then 2x, 4x, …) |
| `LLM_RATE_LIMIT_BUDGET_SECONDS` | `90` | Total wait across 429 retries per call; honors Groq's Retry-After / "try again in Xs" |
| `LLM_FALLBACK_MODEL` | *(empty)* | Optional model tried once after rate-limit retries run out (e.g. `openai/gpt-oss-20b`) |
| `CRITIC_MAX_CODE_CHARS` | `8000` | Generated code longer than this is trimmed (head + tail) before the critic reviews it |
| `RAG_MAX_FILES` | `5` | Files per document upload |
| `RAG_MAX_FILE_BYTES` | `2000000` | Max bytes per uploaded file (413 if over) |
| `RAG_MAX_TOTAL_CHARS` | `300000` | Max extracted text per document set |
| `RAG_CHUNK_CHARS` / `RAG_CHUNK_OVERLAP` | `800` / `120` | Chunk size and carry-over for long paragraphs |
| `RAG_TOP_K` | `4` | Passages per agent prompt |
| `UPLOAD_RATE_LIMIT_PER_HOUR` | `20` | Document uploads per client IP per hour |

`GET /health` returns `{"status","env","db_ok","provider","model"}` and an `X-Request-ID` header. No secrets. Logs are JSON lines (`request_id`, `assessment_id`, `agent`, `latency_ms`, `ok`). The demo token and API key are never logged.

## Deploy

This repo is deploy-ready; nothing is deployed automatically.

- [docs/deploy-saas.md](docs/deploy-saas.md) — the SaaS checklist: Postgres, secrets, Stripe products and webhook, hosting, and what to add before taking money
- [docker-compose.yml](docker-compose.yml) — app + PostgreSQL 16 with health checks, a data volume, and migrations on start

- [docs/deploy.md](docs/deploy.md) — Fly.io (including one-command `fly deploy`) and Railway
- [docs/deploy-aws.md](docs/deploy-aws.md) + [deploy/aws/](deploy/aws/README.md) — ECS Fargate behind an ALB (`/health` checks), RDS PostgreSQL, Secrets Manager (`DATABASE_URL`, `JWT_SECRET`, `STRIPE_*`, `GROQ_API_KEY`, `DEMO_TOKEN`), CloudWatch Logs, EFS for pilot zips, and Bedrock through a task role. **Written and unit-tested for shape, but not deployed to AWS from this repo.**
- Bedrock needs the optional extras: `pip install -r requirements-aws.txt`, or `docker build --build-arg INSTALL_AWS=true .`
- [fly.toml](fly.toml) — no secrets; attach Fly Postgres and set `JWT_SECRET`, `GROQ_API_KEY` and the `STRIPE_*` values with `fly secrets set`; migrations run as the release command
- One instance recommended: data is in Postgres, but rate limiters are in memory per instance
- Image: multi-stage, non-root user, `HEALTHCHECK`

## Security model

- **Tenancy.** Every request resolves to a principal (API key, bearer/cookie session, demo token) and an org. Data access is always filtered by `org_id`; another org's resources return 404, and role checks return 403. Details in [docs/auth.md](docs/auth.md) and [docs/multitenancy.md](docs/multitenancy.md).
- **Passwords and keys.** scrypt password hashes; API keys and invite tokens are stored as SHA-256 hashes and shown once. Sign-in and sign-up are rate limited per IP.
- **Stripe webhooks** are rejected without a valid signature and processed once per event id.
- **Demo token.** When `DEMO_TOKEN` is set, these require `X-Demo-Token` (or a signed-in session or API key) (constant-time compare, 401 on miss): `POST /assess`, `POST /api/assessments/stream`, `GET /api/assessments`, `GET /api/assessments/{id}`, `GET /api/assessments/{id}/pilot.zip`, `POST /api/documents`, `GET /api/documents/{id}`. Public: `GET /`, `/health`, `/r/{id}`, `GET /api/checklist`, `GET /api/reports/{id}`, `/static/*`.
- **Rate limit.** Sliding window per client IP on the two assessment POST routes. Over the limit: **429** + `Retry-After`. `TRUSTED_PROXY` defaults to off so clients cannot spoof `X-Forwarded-For`.
- **Input limits.** Empty or over-long `question` returns **422** before any LLM call. Document uploads are capped by count, bytes, and extracted characters (**413**), restricted to txt / md / pdf (**415**), and only extracted text is stored.
- **Headers.** `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Content-Security-Policy`, plus HSTS in production. Optional CORS via `CORS_ORIGINS`.
- **Share links.** Assessments in a real workspace are private by default; an admin can make one public, which enables `/r/{id}`, and make it private again (revokes the link). Demo-workspace assessments are public. If documents were attached, the share page includes the Evidence passages, so do not attach anything you would not put in the report. See Limitations.
- **Production startup.** Refuses to boot without `JWT_SECRET`, `DEMO_TOKEN` while `DEMO_ENABLED=true`, plus `GROQ_API_KEY` (Groq) or `BEDROCK_MODEL_ID` and `AWS_REGION` (Bedrock).

## Limitations

- **Scaffold, not certification.** The compile badge only proves the generated code parses. It is not tested against your systems and is not a security review.
- **LLM variance.** Architect, Code Generator, and Critic output can change between runs. Only the checklist scores are deterministic.
- **Not live.** No hosting, domain or live Stripe account is connected. See [docs/deploy-saas.md](docs/deploy-saas.md).
- **No email.** Invites are links you copy and send yourself. No password reset or email verification yet.
- **Billing edge cases.** Quota checks are not atomic under concurrent runs at the limit, and late out-of-order Stripe webhooks are not reordered. See [docs/billing.md](docs/billing.md).
- **SQLite mode** (no `DATABASE_URL`) is for development: one instance, back up `DATA_DIR/resonanceforge.db` with its `-wal` / `-shm` files. See [docs/deploy.md](docs/deploy.md).
- **In-memory rate limit** resets on restart. Behind a proxy, leave `TRUSTED_PROXY=false` unless the platform sets `X-Forwarded-For`.
- **Public share links** have no expiry; making the assessment private again is the revocation. IDs are random UUID4s.
- **No SSO/SAML** and no audit log. The demo token is a shared secret for the demo workspace only.
- **Groq free tier is ~8,000 tokens/minute** for `openai/gpt-oss-120b`. One run makes up to three LLM calls in under a minute, so the Critic can hit the limit. The app waits for Groq's reset hint (the UI shows "Waiting on model rate limit") instead of failing, which can add up to a minute to a run. A paid Groq tier removes the wait.
- **Document grounding is lexical (BM25)**, not embeddings, and has no OCR. Document sets are scoped to the uploading org. See [docs/rag.md](docs/rag.md#not-done-yet).
- No human-in-the-loop UI. Requires a Groq API key, or Bedrock model access for `LLM_PROVIDER=bedrock`. The Bedrock path is unit-tested with mocks only. It has not been run against a live AWS account.

## Tests and evals

```bash
make test          # python -m pytest tests/ -q
make lint          # ruff check app tests evals
make eval          # golden cases, offline (stubbed LLM); make eval-live for real calls
```

`make eval` runs 15 golden cases (Red River, the three DFW examples, and edge cases) through the real app and checks rubric scores, verdict mapping, the scaffold compile check, citation validity, report sections, and the pilot zip. CI runs it after the tests and posts the summary table to the job page. See [docs/evals.md](docs/evals.md), including what it does not measure.

- `tests/test_checklist.py` — rubric scoring
- `tests/test_scaffold_check.py` — compile-check (valid, syntax error, fences, empty; never executes)
- `tests/test_demo_gate.py` — 401 / public routes / 422 / 429 / production startup guard
- `tests/test_hardening.py` — request IDs, security headers, trusted-proxy rate limit, LLM retry, stream gap summary, WAL
- `tests/test_llm_rate_limit.py` — Groq 429 handling: retry-after hints, backoff budget, fallback model, SSE wait status, critic code trimming
- `tests/test_llm_provider.py` — `LLM_PROVIDER` selection (Groq default, Bedrock `ChatBedrockConverse` kwargs, fallback model, missing extras, unknown provider), production guard per provider, Bedrock throttling retried and access-denied failing fast, ALB last-hop client IP
- `tests/test_deploy_aws.py` — `deploy/aws` templates render to JSON, secrets only from Secrets Manager, `/health` check, `awslogs`, EFS mount, Bedrock policy scoped to the configured model
- `tests/test_evals.py` — the eval harness passes offline and fails on a wrong golden score or a Low-readiness "Ready for pilot"
- `tests/test_multitenant_db.py` — migrations (fresh and legacy SQLite backfill), org scoping, cross-org 404s, share-link visibility, delete, demo-token runs in the demo org
- `tests/test_auth_orgs.py` — sign-up/sign-in, sessions, roles, invites, API keys, org switching, demo-token compatibility
- `tests/test_billing.py` — plan limits, 402 shape, usage refunds, Checkout/Portal (mocked Stripe), webhook signature and idempotency
- `tests/test_saas_e2e.py` — one end-to-end pass: sign up, run an assessment, usage and billing, share toggle, invite a teammate, API key, page routes
- `tests/test_rag.py` — chunking, txt/md/pdf extraction, BM25 ranking, citation validation (unknown and out-of-scope refs dropped), upload auth / size / type / rate limits, grounding on both the SSE and sync paths, no-docs behaviour unchanged

CI runs lint, tests, and offline evals on every push and pull request, plus the SaaS tests against a PostgreSQL 16 service. No test or offline eval makes a live Groq call.

## API summary

Assessment routes accept a session (cookie or `Authorization: Bearer`), an org API key (`X-API-Key`), or `X-Demo-Token` for the demo workspace. Account, org, team, key and billing routes are listed in [docs/auth.md](docs/auth.md) and [docs/billing.md](docs/billing.md).

| Method | Path | Auth when `DEMO_TOKEN` set | Description |
|--------|------|---------------------------|-------------|
| `GET` | `/` | public | Landing + pricing |
| `GET` | `/app` | public (UI signs in) | Workspace UI |
| `GET` | `/login`, `/signup`, `/invite` | public | Auth pages |
| `GET` | `/static/*` | public | Static assets |
| `GET` | `/health` | public | `{status, env, db_ok, model}` |
| `GET` | `/api/checklist` | public | 15-question checklist |
| `GET` | `/api/reports/{id}` | public | Completed report JSON (public assessments only) |
| `GET` | `/r/{id}` | public | Share page HTML |
| `POST` | `/assess` | token + rate limit | Sync assessment (`X-Assessment-Id`) |
| `POST` | `/api/assessments/stream` | token + rate limit | SSE (`event: step` / `status` / `complete` / `error`) |
| `GET` | `/api/assessments` | token | History list |
| `GET` | `/api/assessments/{id}` | token | Full record |
| `GET` | `/api/assessments/{id}/pilot.zip` | token | Runnable Docker pilot |
| `PATCH` | `/api/assessments/{id}/visibility` | admin | `{"is_public": true}` or `false` |
| `DELETE` | `/api/assessments/{id}` | admin | Delete an assessment |
| `POST` | `/api/documents` | token + upload limit | Multipart `files` (txt / md / pdf) → `document_set_id` |
| `GET` | `/api/documents/{id}` | token | Labels, filenames, sizes, chunk counts |

## License

MIT © 2026 Sairam Reddy Dornala
