# Infrastructure

## What is where

- [`render.yaml`](../render.yaml): a Render Blueprint with two free web services in Singapore.
  - `fde-support-app`: the FastAPI app, health check on `/health`. Its secrets are typed into the
    Render dashboard (`sync: false`), not stored in the repository.
  - `fde-mock-payments`: `data/mock_payments.py`. It has no health route, and it keeps refunds in
    memory, so a restart forgets them.
- `PAYMENTS_URL` is the mock's public `https` URL, because a free service cannot receive private
  network traffic.
- [`render_release.py`](render_release.py): deploy, wait, smoke test and rollback. The workflows
  use it, and it runs by hand (`python infra/render_release.py --help`).
- `.github/workflows`: `ci.yml` (tests, evaluations, release), `rollback.yml`, `keepalive.yml`.

The services do not deploy on push. A push to `main` is released only if the tests, the evaluation
without a model, and the safety and attack cases with the models all pass. The release is checked
(`/health` with the new commit, one admin route) and rolled back if it fails.

The app creates its tables, loads missing orders and seeds the policies every time it starts,
because a free service has no `preDeployCommand`. A rollback does not undo schema changes, so
keep them additive.

## The database is created by hand

Postgres is on [Neon](https://neon.com) and is not in the Blueprint: a free Render Postgres expires
30 days after it is created, and this database holds the audit log and the refund state. Create a
Neon project in Singapore (next to the app) and use its direct (not pooled) connection string as
`DATABASE_URL`; the app has its own pool.

## First setup

1. Create the Neon database.
2. In Render: New, Blueprint, choose this repository, and fill in the values it asks for. The
   mock's URL is known once its service exists; set `PAYMENTS_URL` to it then. Turn the
   Blueprint's Auto Sync off, so that CI alone decides releases.
3. Copy the app's service id (`srv-...`) and Deploy Hook from its settings, and create an API key
   in the Render account settings.
4. Add the GitHub secrets below, then run the CI workflow on `main` again.

The mock is not released by CI. Deploy it by hand in Render if it ever changes.

## GitHub secrets

Settings, Secrets and variables, Actions.

| Secret | Used by | What it is |
|---|---|---|
| `GEMINI_API_KEY` | ci | Evaluation with the models |
| `GROQ_API_KEY` | ci | Evaluation with the models |
| `RENDER_API_KEY` | ci, rollback | Render API key |
| `RENDER_SERVICE_ID` | ci, rollback | The app's service id, `srv-...` |
| `RENDER_DEPLOY_HOOK_URL` | ci | The app's deploy hook |
| `APP_URL` | ci, keepalive | The app's public URL |
| `ADMIN_TOKEN` | ci | The same value as the app's `ADMIN_TOKEN` |
| `PAYMENTS_URL` | keepalive | The mock's public URL |

## Limits of the free plans

Check these before leaving the services running:

- Render gives a workspace 750 free instance hours a month. Two services kept awake all month need
  about 1,480, so with `keepalive.yml` on they would be suspended around the middle of the month.
  Disable the workflow when nobody is using the demo, or pay for one service.
- Neon's free plan gives 100 CU-hours a month, about 400 hours at 0.25 CU. The refund workers ask
  the database for work every second, so it never goes to sleep while the app is awake.
- GitHub can start scheduled workflows late, so a service may still sleep now and then.
