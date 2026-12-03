# Multi-tenant data layer

ResonanceForge stores every customer-owned row under an organization (`org_id`).
This doc covers the schema, how isolation is enforced, and how migrations run.

## Storage

- **Production:** PostgreSQL via `DATABASE_URL` (`postgresql://user:pass@host:5432/db`).
  `postgres://` and `postgresql://` URLs are pinned to the psycopg 3 driver.
- **Local dev and CI:** a SQLite file at `DATA_DIR/resonanceforge.db` when
  `DATABASE_URL` is empty (WAL mode, busy timeout, foreign keys on).
- ORM: SQLAlchemy 2.0 (`app/db_models.py`). Repository functions: `app/db.py`.

## Schema (Alembic `0001_initial_multitenant`)

| Table | Purpose |
|-------|---------|
| `organizations` | Workspace, plan tier, Stripe ids, subscription status, monthly assessment limit, seat limit |
| `users` | Email (unique, lowercased), password hash, name, active flag |
| `memberships` | `(org_id, user_id)` unique, role in owner / admin / member / viewer |
| `invitations` | Pending invites, stored as a SHA-256 token hash with an expiry |
| `api_keys` | Per-org keys: display prefix + SHA-256 hash, revocation timestamp |
| `usage_events` | Metering (one row per assessment run), used for monthly quotas |
| `assessments` | Now carries `org_id`, `created_by`, `is_public` |
| `document_sets` / `documents` | Uploaded grounding documents, now carry `org_id` |

## Isolation rules

1. Every repository read and write that touches customer data takes `org_id` and
   filters on it: list, get, visibility toggle, delete, document upload and load,
   and pilot.zip lookup. Asking for another org's id returns "not found", the same
   as an id that does not exist, so ids cannot be probed.
2. The API resolves the caller's org once per request (`app/tenancy.py`,
   `get_tenant`) and passes `tenant.org_id` to the repository.
3. The only unscoped read is `get_public_assessment`, used by `/r/{id}` and
   `/api/reports/{id}`. It returns a row only when `is_public` is true.
4. `is_public` defaults to true at the column level, so share links created before
   multi-tenancy keep working. New assessments in real workspaces are created private,
   and admins turn sharing on per assessment
   (`PATCH /api/assessments/{id}/visibility`). Demo-workspace runs stay public, as before.

`tests/test_multitenant_db.py` covers these rules at the repository and HTTP level.
CI runs it on SQLite and again on a `postgres:16` service container.

## Migrations

```bash
alembic upgrade head        # uses DATABASE_URL, else the SQLite file under DATA_DIR
alembic downgrade -1
alembic revision -m "..."   # new migration in alembic/versions
```

The API also runs `alembic upgrade head` at startup (`db.ensure_db()`). On PostgreSQL
it takes an advisory lock first, so several instances starting together don't race
each other.

**Pre-SaaS SQLite files** (no `alembic_version` table) are upgraded in place. The
migration adds `org_id` / `is_public` to the existing tables, creates a `demo`
organization, and assigns every existing row to it.

## Demo workspace

When `DEMO_TOKEN` is set, requests with a matching `X-Demo-Token` header act in the
`demo` organization. With no `DEMO_TOKEN` in local development, anonymous requests do
too, which matches the old open mode. `ALLOW_ANONYMOUS_DEMO=false` turns that off, and
it never applies when `ENV=production`.
