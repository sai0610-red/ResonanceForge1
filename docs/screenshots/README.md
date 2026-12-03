# Screenshots

Drop a 30-second demo GIF or a still of the results page here as `demo.gif`
(or `demo.png`) and the README will pick it up.

Useful frames: the 15-question checklist, the score cards, the leadership
1-pager, the compile-check badge, and the pilot.zip button. Use the fictional
Red River Components case in `docs/demo-case.md` so nothing on screen names a
real employer.

## SaaS UI (local dev server, no Stripe keys)

- `saas-landing.png` — landing and pricing page (`/`)
- `saas-workspace.png` — a new Free workspace (`/app`): org switcher, plan badge, usage bar, empty history
- `saas-billing.png` — Settings → Billing & usage on a server without `STRIPE_SECRET_KEY`, which is why Upgrade says billing is not connected

Captured with headless Chromium against `uvicorn` on SQLite, using a throwaway account.
