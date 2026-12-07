# BlindSpot Backend

FastAPI service. Every route is declared in `main.py` at the repo root;
handlers stay thin and delegate to `app/services/`.

## Local development

Install the project and its test extras from `pyproject.toml`:

```bash
uv venv .venv
uv pip install --python .venv/bin/python -r requirements-dev.txt
```

`requirements-dev.txt` is a compatibility entry for editable `.[test]`; the
optional test extra includes pytest, pytest-asyncio, and `psycopg[binary]`.

Start the development server at http://127.0.0.1:8000:

```bash
make run
```

To use the environment directly in your shell:

```bash
source .venv/bin/activate
```

Run the full test suite against the isolated local PostgreSQL/PostgREST
fixtures (the integration tests create and drop disposable databases):

```bash
export POSTGRES_TEST_ROOT="$TEST_PG_ROOT"            # your disposable PostgreSQL data root
export POSTGREST_BIN="$TEST_POSTGREST_BIN"           # your postgrest binary
export DATABASE_URL="postgresql+psycopg://$USER@/postgres?host=$TEST_PG_ROOT/socket&port=55432"
.venv/bin/python -m pytest -q
```

These three are **test-fixture values only**. Port `55432` is the disposable
test instance; never copy this `DATABASE_URL` into a service `.env`, where it
will point at a database that does not exist.

The local PostgreSQL instance must be running with the test-only bootstrap
support installed; PostgREST must be available at `POSTGREST_BIN`. The database
and PostgREST integration tests create and drop disposable databases. Never
point `DATABASE_URL` or `SUPABASE_DATABASE_URL` at production. The inherited B1
migration tests require a separate disposable PostgreSQL database configured in
`DATABASE_URL` and run Alembic against that local database; keep them separate
from the auth, workspace API, and infrastructure integration checks above.

## Layout

```
BlindSpotBE/
├── main.py              # every route, at the repo root
├── app/
│   ├── core/             # config, db session, logging, auth
│   ├── services/         # all business logic
│   ├── models/           # SQLAlchemy models + Alembic
│   └── schemas/          # Pydantic request/response models
├── tests/
├── docs/
└── pyproject.toml
```

## Configuration

Copy `.env.example` to `.env` and fill in values for local development. Never
commit `.env` or any real secrets.

### Two traps that cost an afternoon each

**`DATABASE_URL` must point at the same Supabase project `SUPABASE_URL` serves.**
BE is split across two access paths: the `public` schema is read through
PostgREST at `SUPABASE_URL`, while the `blindspot` schema and every project
membership check go through `DATABASE_URL` with SQLAlchemy. Point
`DATABASE_URL` at a local Postgres and the two disagree — login and the project
list work, because they are PostgREST reads, while requirements, runs, results
and the dashboard all return `404 Project not found`, because
`app/core/deps.py` cannot find the project in the local database. It looks like
a missing table; it is two databases.

**Supabase's direct host is IPv6-only.** `db.<ref>.supabase.co:5432` has no A
record, so on an IPv4-only machine it fails with `Network is unreachable`. Use
the **session-mode pooler on port 5432**:

```
postgresql+psycopg2://<role>.<project-ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres
```

Session mode — not transaction mode on 6543 — because Alembic and run numbering
take session-scoped advisory locks. Verify with
`select pg_try_advisory_lock(1)` before trusting a new URL.

**`AI_CALLBACK_BASE_URL` must end in `/internal/v1`.** aiservice appends
`/runs/{id}/{callback-kind}`, and nothing validates the prefix, so a value
missing the suffix fails *silently*: the run dispatches, the browser executes,
and every callback 404s. The run sits at `running` forever with no results and
no error.

## Fully local development

The alternative to the two traps above: run Supabase itself locally, so
authentication, the `public` schema and the `blindspot` schema are all on one
machine and nothing touches shared data. Needs Docker and the
[Supabase CLI](https://github.com/supabase/cli/releases).

```bash
supabase start                 # first run pulls ~13 images
supabase db reset              # applies roles.sql, migrations/, then seed.sql
.venv/bin/alembic upgrade head # builds the blindspot schema
```

`supabase/roles.sql` and `supabase/seed.sql` exist because the hosted project
was provisioned by hand and the committed migrations assume that provisioning:

- **`roles.sql`** creates `blindspot_be`. Without it `supabase db reset` fails on
  `20261113195308_allow_blindspot_be_project_access.sql` with
  `role "blindspot_be" does not exist`. It runs *before* migrations, which is
  why the role cannot simply be created by hand — `db reset` reseeds cluster
  globals from this file and drops anything else.
- **`seed.sql`** grants that role its table privileges and creates the
  `blindspot` schema. Migrations create *policies* for `blindspot_be` but never
  *grants*, and policies filter rows rather than conferring access. `REFERENCES`
  is required too: `blindspot` tables carry composite foreign keys to
  `public.projects`, so Alembic fails with `permission denied for table
  projects` without it.

Neither file assigns schema or database ownership to these roles — the local
stack's `postgres` is not a superuser and is not a member of them, so
`AUTHORIZATION` fails with `must be able to SET ROLE`. Grants are equivalent
here, and RLS parity is preserved: `blindspot_be` does not own the `public`
tables, so the migrations' policies still govern it exactly as on hosted.

### Local credentials

All fixed, local-only values. The Supabase keys below are the CLI's published
demo keys — identical on every machine, not secrets. **Nothing here grants
access to the hosted project.**

| What | Value |
| --- | --- |
| Supabase API | `http://localhost:54321` (use `localhost`, not `127.0.0.1` — `AuthSettings` only allows HTTP for `localhost`) |
| Supabase Studio / Mailpit | `http://localhost:54323` / `http://localhost:54324` |
| Postgres (superuser) | `postgresql://postgres:postgres@127.0.0.1:54322/postgres` |
| `SUPABASE_PUBLISHABLE_KEY` | `sb_publishable_ACJWlzQHlZjBrEguHvfOxg_3BJgxAaH` |
| `DATABASE_URL` | `postgresql+psycopg2://blindspot_be:blindspot_be_local@127.0.0.1:54322/postgres` |
| aiservice `DATABASE_URL` | `postgresql+psycopg2://aiservice:aiservice@127.0.0.1:54322/aiservice` |
| Login user | `stevierajesh@gmail.com` / `localdev123` |

Create the login user once — the local stack starts with no users, and signup
through the UI would need the mail flow:

```bash
curl -X POST http://127.0.0.1:54321/auth/v1/admin/users \
  -H "apikey: $(supabase status -o json | python3 -c 'import json,sys;print(json.load(sys.stdin)["SERVICE_ROLE_KEY"])')" \
  -H "Authorization: Bearer $(supabase status -o json | python3 -c 'import json,sys;print(json.load(sys.stdin)["SERVICE_ROLE_KEY"])')" \
  -H "Content-Type: application/json" \
  -d '{"email":"stevierajesh@gmail.com","password":"localdev123","email_confirm":true}'
```

aiservice gets its **own database** on the same cluster rather than a schema in
the product database, so a reset or a bad migration there cannot touch product
data. `supabase db reset` only recreates `postgres`, so the `aiservice` database
survives it — but the *role* does not, which is why it is in `roles.sql`.

```bash
psql postgresql://postgres:postgres@127.0.0.1:54322/postgres -c "CREATE DATABASE aiservice"
psql postgresql://postgres:postgres@127.0.0.1:54322/aiservice \
  -c "GRANT ALL ON DATABASE aiservice TO aiservice" -c "GRANT ALL ON SCHEMA public TO aiservice"
cd ../aiservice && make migrate
```

Verified on 2026-12-06: login, `/auth/me`, `POST /projects`, and the
project-scoped `dashboard`, `environments`, `requirements` and `workspace`
routes all succeed against this setup.

## Object storage

Documents and evidence live in two separate GCS buckets in production;
`STORAGE_BACKEND=local` (the default) is for development and tests and needs
no GCP credential. These prerequisites are provisioned out of band and are
not inferable from the code:

- Two buckets — documents and evidence — each with **uniform bucket-level
  access** and **public access prevention enforced**, in the same region as
  the services.
- BE's service account: `roles/storage.objectAdmin` on the **documents**
  bucket, and `roles/storage.objectCreator` plus `roles/storage.objectViewer`
  on the **evidence** bucket. BE persists discovery screenshots and serves
  private evidence downloads.
- aiservice's service account: `roles/storage.objectCreator` on the
  **evidence** bucket, and nothing else — it never reads, deletes, or touches
  documents.
- Credentials are **Application Default Credentials only**. On Cloud Run the
  runtime service account is picked up with no configuration; there is no
  service-account-JSON setting and none belongs in `.env`.
- Lifecycle rules: **none on the documents bucket, ever** — BE keeping
  originals is a settled decision, so a lifecycle rule there would be
  unrecoverable data loss for something users believe is retained
  permanently. **None on the evidence bucket either**, unless its retention
  window is set strictly longer than how long analysis runs are kept — once
  aiservice writes a screenshot straight to the bucket, that object is the
  only copy a stored verdict cites, and a rule shorter than the run retention
  period will make the UI 404 on evidence attached to real results.

The `blindspotbe-git-main-with-dispatch` Cloud Build trigger deploys pushes to
`main`. Its inline copy of [cloudbuild.yaml](cloudbuild.yaml) reapplies the
required Cloud Run runtime variables, secret references, and dedicated runtime
service account on every image deploy and updates the `blindspotbe-dispatch`
Cloud Run worker pool with the same image. It uses `--update-env-vars` and
`--update-secrets`, which preserve unrelated settings. Changes to the
repository file must also be applied to the trigger's inline copy.

## Authentication

BE owns the full login/session lifecycle — the frontend never holds a token
or talks to Supabase directly; BE issues httpOnly cookies and verifies every
one of them against Supabase. There is no local dev bypass: local dev needs
a real Supabase project and a real login through `/auth/login`. See
`docs/authentication.md` for setup and the full flow.


## API Reference
The API is fully typed and documented. Run the server and visit `/docs` for
the OpenAPI spec and interactive Swagger UI. Visit `/redoc` for ReDoc.

http://localhost:8000/docs#/

## AI integration

Requirements, environments, runs, durable job dispatch, callback ingestion,
usage reconciliation and replayable run events are implemented. Start the
separate dispatcher alongside the API:

```bash
.venv/bin/python -m app.services.dispatch
```

In Cloud Run, `blindspotbe-dispatch` runs one always-on worker instance using
the buildpack launcher to execute `python -m app.services.dispatch`. It uses the same direct `DATABASE_URL`,
aiservice URL and token, and persistent dispatch encryption key as the API.
The main-branch trigger deploys the API first, then updates the worker pool.

See [AI integration](docs/ai-integration.md) for configuration, testing,
operational recovery, and A1 protocol behavior. All 17 assigned routes in main
are implemented; [assigned endpoint completion](docs/assigned-endpoints.md)
explains document extraction, private downloads, browser login verification,
configuration and the required aiservice companion branch.
