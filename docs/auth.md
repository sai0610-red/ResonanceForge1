# Accounts, workspaces, roles and API keys

## Sign-in model

- **Email + password.** Passwords are hashed with stdlib `hashlib.scrypt` (N=2^14, r=8,
  p=1, a random 16-byte salt per password) and compared with `hmac.compare_digest`.
  Login on an unknown email still runs a dummy hash, so response timing doesn't show
  which emails have accounts.
- **Sessions.** HS256 JWTs signed with `JWT_SECRET`, valid for `JWT_TTL_HOURS`
  (default 12). The web UI gets them as an `rf_session` cookie (`HttpOnly`,
  `SameSite=Lax`, `Secure` in production). API clients can send
  `Authorization: Bearer <token>` instead.
- Each token carries a fingerprint of the password hash. Changing the password
  invalidates every existing token. Logout clears the cookie. Bearer tokens are
  stateless and stay valid until they expire.
- `JWT_SECRET` is required when `ENV=production`, and the app refuses to start without
  it. Dev and test use a fixed, clearly-named dev secret.
- Credential endpoints are rate-limited per IP (`AUTH_RATE_LIMIT_PER_15MIN`).

| Route | Notes |
|-------|-------|
| `POST /api/auth/signup` | `{email, password, full_name?, org_name?}`. Creates the user, a workspace on the free plan, and an owner membership |
| `POST /api/auth/login` | `{email, password}`. Sets the cookie and returns `token` |
| `POST /api/auth/logout` | Clears the cookie |
| `GET /api/auth/me` | User, workspaces with roles, and the active org (also reports API key / demo identity) |
| `POST /api/auth/change-password` | `{current_password, new_password}`. Returns a fresh token |

## Workspaces and the active org

A user can belong to several organizations. Data endpoints act in the org named by the
`X-Org-Id` header, or in the user's oldest membership when the header is missing. Asking
for an org you don't belong to returns 404.

| Route | Role |
|-------|------|
| `GET /api/orgs`, `POST /api/orgs` | Signed-in user |
| `GET /api/orgs/{id}` | viewer |
| `PATCH /api/orgs/{id}` (rename) | owner |
| `GET /api/orgs/{id}/members` | viewer |
| `PATCH /api/orgs/{id}/members/{user_id}` (role) | owner. The last owner can't be demoted |
| `DELETE /api/orgs/{id}/members/{user_id}` | Self (leave), admin (members/viewers), owner (anyone but the last owner) |
| `GET/POST /api/orgs/{id}/invites`, `DELETE .../invites/{invite_id}` | admin. Only an owner can invite an owner |
| `POST /api/invites/preview`, `POST /api/invites/accept` | Invite token holder |
| `GET/POST/DELETE /api/orgs/{id}/api-keys` | admin |

## Roles

| Role | Can |
|------|-----|
| viewer | Read assessments, reports, pilot.zip, and the member list |
| member | + run assessments, upload grounding documents |
| admin | + invites, API keys, share-link visibility, delete assessments |
| owner | + billing, org settings, role changes |

## Invites

Creating an invite returns the token and an accept link (`{APP_BASE_URL}/invite#token=...`)
**once**. Only a SHA-256 hash is stored. Invites expire after `INVITE_TTL_DAYS`
(default 7) and can only be used once. Email delivery isn't wired up yet, so the admin
shares the link themselves.

Accepting an invite:
- **Signed in.** The account email must match the invite.
- **Not signed in, no account for that email.** A password is required, and the account is created.
- **Not signed in, account exists.** Returns 401. The person signs in first, so an invite link can't be used to take over an existing account.

## API keys

`POST /api/orgs/{id}/api-keys` returns `rf_live_...` (production) or `rf_test_...`
(everywhere else) **once**. Only the SHA-256 hash and a 12-character display prefix are
stored. Send it as `X-API-Key`. A key acts with the `member` role in exactly its own
org: it can run assessments, upload documents, and read results. It can't manage the
team, keys, or billing, and it can't reach another org. Revoked keys return 401
immediately.

## Demo workspace (backwards compatibility)

With `DEMO_TOKEN` set and `DEMO_ENABLED=true`, `X-Demo-Token` keeps working and maps to
a shared `demo` workspace. The original UI flow, the test suite and `make eval` rely on
this. In production, `DEMO_ENABLED=false` turns it off.
