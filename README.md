# Campaign Intelligence Platform

One application that brings together three Big Data Analytics course projects behind a secure, database-backed web interface:

| Project | Contribution |
|---|---|
| **Project 1: YouTube Comment Sentiment Analyzer** | Real comments with Positive / Neutral / Negative labels, imported into PostgreSQL and analysed |
| **Project 2: Digital Advertising Budget Optimizer** | Campaign datasets (10K to 10M records), KPIs, creatives, benchmarking and budget optimisation, persisted per user |
| **Project 3 (this repository)** | Centralised PostgreSQL database, authentication, authorisation, Cloudflare Turnstile CAPTCHA, security hardening, deployment configuration |

The original *Pakistan Social Audience & Campaign Intelligence Engine* (Flask + SQLite) remains fully functional and is now protected by the same login. Its documentation is preserved in [`docs/CAMPAIGN_INTELLIGENCE.md`](docs/CAMPAIGN_INTELLIGENCE.md).

> **Deployment status: not deployed.** The application is production-ready and verified locally in production mode, but publishing it needs your hosting and Cloudflare accounts. Nothing has been created or paid for. Follow [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) to deploy and run its verification checklist.
>
> **All advertising data is simulated.** The YouTube comments are real; the campaigns, budgets, creatives and results are generated for demonstration.

## Table of contents
1. [Project overview](#1-project-overview) · 2. [Problem statement](#2-problem-statement) · 3. [Objectives](#3-objectives) · 4. [System architecture](#4-system-architecture) · 5. [Technology stack](#5-technology-stack) · 6. [Database schema](#6-database-schema) · 7. [Project 1 integration](#7-project-1-integration) · 8. [Project 2 integration](#8-project-2-integration) · 9. [Unified analytics](#9-unified-analytics) · 10. [Authentication](#10-authentication-architecture) · 11. [Authorization](#11-authorization) · 12. [CAPTCHA](#12-captcha-integration) · 13. [Security features](#13-security-features) · 14. [Environment setup](#14-environment-setup) · 15. [Local installation](#15-local-installation) · 16. [Migrations](#16-database-migrations) · 17. [Data import](#17-data-import) · 18. [Testing](#18-testing) · 19. [Deployment](#19-deployment) · 20. [API](#20-api-documentation) · 21. [Screenshots](#21-screenshots) · 22. [Known limitations](#22-known-limitations) · 23. [Future improvements](#23-future-improvements)

## 1. Project overview
Sign in, import your Project 1 export, generate or import advertising datasets, optimise budgets and, if you choose, link a campaign to a YouTube video to see sentiment and campaign performance side by side. Every record belongs to the account that created it.

## 2. Problem statement
Two separate analytics projects (file-based sentiment analysis and a Streamlit advertising optimiser) cannot be shared, secured or compared. The goal is one multi-user system with durable storage, enforced data ownership, bot protection and a public deployment path, without losing either project's functionality and without inventing relationships between unrelated data.

## 3. Objectives
- One PostgreSQL schema for all projects, managed by migrations.
- Real data in, nothing fabricated: original labels, timestamps and counts are preserved.
- Secure registration, login and sessions; Argon2id passwords; CSRF and brute-force protection.
- Backend authorisation on every record (no reliance on frontend filtering), proven by tests.
- Turnstile CAPTCHA verified on the server.
- Large datasets kept out of the database; only metadata and summaries stored.
- Honest analytics: observed values are separated from model estimates; no causal claims.

## 4. System architecture
```mermaid
flowchart LR
    B[Browser] -->|HTTPS| G[gunicorn + Flask app]
    subgraph App[Flask application]
      G --> W[Request gate: session, CSRF, origin check, rate limits, default-deny]
      W --> L[Legacy Campaign Intelligence pages]
      W --> S[Sentiment pages / API]
      W --> A[Ad campaign pages / API]
      W --> U[Combined analytics]
      W --> I[Import history]
      S --> SS[sentiment_service]
      A --> AS[ads_service]
      U --> US[unified_service]
      AS --> E[ad_engine: KPIs, optimiser, creatives, benchmarks]
    end
    SS --> PG[(PostgreSQL)]
    AS --> PG
    US --> PG
    W --> PG
    AS --> F[(Upload / dataset files)]
    SS --> F
    L --> SQ[(SQLite demo database, read-only)]
    G -. verify token .-> CF[Cloudflare Turnstile siteverify]
```
- **Frontend:** server-rendered Jinja templates, Chart.js and vanilla JavaScript (the existing design language), responsive for desktop and mobile. No SPA framework was introduced.
- **Backend:** Flask. All new code lives in `unified/`; the Project 2 computation modules are vendored in `ad_engine/`.
- **Request flow:** every request passes `unified.web.gate`: it loads the server-side session, enforces same-origin and CSRF checks for writes, denies anonymous access to every non-public endpoint, applies per-endpoint rate limits, and only then reaches the view.
- **Files vs database:** uploaded and generated CSVs are stored content-addressed under `UPLOAD_DIR/<user id>/<sha256>.csv`; PostgreSQL holds metadata, checksums, campaigns, daily performance and summaries.
- **Legacy SQLite database:** the bundled simulated Campaign Intelligence demo database (`data/campaign.db`) stays as a shared, read-only dataset. It is not user data, so it was deliberately not migrated (see Known limitations).

## 5. Technology stack
Python 3.12, Flask 3, SQLAlchemy 2, Alembic, PostgreSQL 16 (psycopg 3), argon2-cffi, requests, gunicorn, pandas/NumPy, scikit-learn (legacy classifier), Chart.js, Cloudflare Turnstile, pytest. Optional: PySpark (`requirements-spark.txt`, Java 17+).

## 6. Database schema
```mermaid
erDiagram
    users ||--o{ auth_sessions : has
    users ||--o{ youtube_videos : owns
    users ||--o{ campaigns : owns
    users ||--o{ datasets : owns
    users ||--o{ import_jobs : runs
    youtube_videos ||--o{ youtube_comments : contains
    youtube_videos ||--o{ sentiment_analyses : "analysed as"
    datasets ||--o{ campaigns : "creates"
    campaigns ||--o{ creatives : has
    campaigns ||--o{ campaign_performance : "daily results"
    campaigns ||--o{ campaign_video_mappings : "linked by user"
    youtube_videos ||--o{ campaign_video_mappings : "linked by user"
    datasets ||--o{ optimization_runs : "input of"
    optimization_runs ||--o{ optimization_items : contains
    datasets ||--o{ benchmark_results : measured
    import_jobs ||--o{ import_rejections : "rejected rows"
    import_jobs ||--o{ youtube_comments : produced
```
| Area | Tables |
|---|---|
| Users and security | `users`, `auth_sessions`, `login_attempts`, `rate_limit_hits`, `used_captcha_tokens` |
| Project 1 | `youtube_videos`, `youtube_comments`, `sentiment_analyses` |
| Project 2 | `datasets`, `campaigns`, `creatives`, `campaign_performance`, `optimization_runs`, `optimization_items`, `benchmark_results` |
| Unified | `campaign_video_mappings` |
| Import tracking | `import_jobs`, `import_rejections` |

Integrity features: UUID primary keys; unique e-mail with a lowercase CHECK; `UNIQUE(owner, video_id)` and `UNIQUE(owner, campaign key)`; CHECK constraints (valid sentiment labels, non-negative counts, `clicks <= impressions`, score and confidence ranges, ordered dates, valid status); **composite foreign keys `(owner_id, parent_id)`** so the database itself rejects a child row that points at another user's parent (tested); cascade deletes; a partial unique index that blocks importing the same file twice; indexes on owner, video/date and campaign/date.

Raw advertising rows are **not** stored in PostgreSQL. A 1,000,000-record dataset (97 MB file) produced 100 campaigns, 100 creatives and 36,500 daily performance rows (22 MB database in total).

## 7. Project 1 integration
Your real export (`classified_comments.csv`, 2,600 comments on video `UYaY2Kb_PKI`) was imported through the same code path the web upload uses:

| Result | Value |
|---|---|
| Rows accepted / rejected / duplicates | 2,600 / 0 / 0 |
| Labels (preserved exactly) | Negative 1,859, Positive 375, Neutral 366 |
| Analysis record | 71.500% negative, 14.423% positive, 14.077% neutral |
| Re-importing the identical file | refused ("already imported"), nothing changed |

What is stored: comment text and cleaned text, source comment ID, like and reply counts, publish time, label, sentiment score and confidence. **Commenter handles are not stored**; only a keyed one-way hash (so distinct commenters can be counted: 2,486). The CSV carries no video title or channel, so none is invented; you can enter them or import a metadata CSV.

Analytics: distribution and percentages, volume and sentiment over time (day/week/month/year), engagement (likes and replies by sentiment), most positive/negative periods (only periods with enough comments), top-liked comments, comment browser with filters, and **historical analysis comparison**. The collection and classification scripts remain in the Project 1 repository; this application imports their CSV output.

## 8. Project 2 integration
- **Datasets:** generate simulated data (up to 1,000,000 records in the browser, any size with `python manage.py generate-dataset`) or import a CSV. Files are validated in chunks; rejected rows are reported.
- **Campaigns and creatives:** a campaign is one platform + objective + audience line. Status is derived from delivery dates; budgets are simulated planning figures (flagged as such). Creatives (headline, description, call to action, artwork reference) are **simulated** and labelled so everywhere.
- **Performance:** daily impressions, clicks, conversions, spend, revenue and the derived CTR, CPC, CPA, CVR, ROAS and CPM.
- **Optimisation history:** platform- or campaign-level runs with parameters, original vs optimised budgets, estimated revenue and ROAS, and a reason per recommendation. Revenue and ROAS here are **model estimates**.
- **Benchmarks:** real timings and memory of Pandas / MapReduce / PySpark runs are stored per dataset.
- **Manual campaigns** can be created, edited and deleted; daily performance CSVs can be imported against existing campaign keys.

## 9. Unified analytics
Combined views exist **only** where *you* link a campaign to a video (`campaign_video_mappings`). Nothing is matched by name, date or text. A combined view shows sentiment distribution, comment volume and trend next to impressions, clicks, CTR, conversions, spend, revenue, ROAS and CPA, labelled *observed*, with a period-overlap check and the caveat that nothing shows sentiment causing changes in conversions or revenue. With no links the application shows the two analyses independently.

The YouTube video and the simulated campaigns in this project are unrelated; a link between them is only useful for demonstrating the feature.

## 10. Authentication architecture
- Application-managed accounts: full name, e-mail (normalised to lower case, unique), password.
- **Argon2id** hashing (time 2, memory 64 MiB, parallelism 2), automatic rehash on login, constant-time-style handling of unknown users, one generic failure message.
- Password policy: 12 to 128 characters, three of four character classes, no common passwords, must not contain the name or e-mail name.
- **Server-side sessions:** a random 256-bit token in an `HttpOnly`, `SameSite=Lax`, `Secure` (production) cookie; only its SHA-256 is stored. 12-hour absolute lifetime, 2-hour idle timeout, new token at every login, logout revokes server-side, "sign out everywhere", disabled accounts lose access immediately. No JWTs and no refresh tokens, so there is nothing to leak or forge client-side.
- Brute force: after 3 failures for an e-mail or IP the CAPTCHA is required; after 10 the account/IP is locked for 15 minutes (HTTP 429). Registration is limited to 10 per hour per IP.
- A user ID submitted by the browser is never trusted; identity comes only from the session.
- Not implemented: e-mail verification and password reset (they need an e-mail provider); see limitations.

## 11. Authorization
- **Default deny:** every route requires a session unless listed in `PUBLIC_ENDPOINTS` (login, registration, static files, `/healthz`, `/readyz`). A test walks the live URL map so new routes cannot be forgotten.
- **Ownership:** every service query filters by `owner_id`; lookups by ID use `get_owned`, which returns *404* (not 403) for someone else's record so existence is not revealed.
- **Database enforcement:** composite foreign keys stop cross-owner links even if application code is wrong.
- **Roles:** `user` and `admin`. The legacy SQL console (`/api/sql`) is admin-only; it only reads the bundled SQLite demo database and cannot see PostgreSQL user data.
- Tests change identifiers in 18 requests (read, edit, delete, API, import jobs, mappings, optimisation, benchmarks) as another user and verify 404, no data leaked, nothing changed.

## 12. CAPTCHA integration
Cloudflare Turnstile protects **registration** (always) and **login** (after repeated failures or lockout). The widget runs in the browser, but security comes from the server: `unified/security/captcha.py` posts the token, the secret key and the client IP to Cloudflare's `siteverify` endpoint and rejects missing, malformed, invalid, expired, reused (also tracked locally) and wrong-form (`action` mismatch) tokens. A provider outage or a misconfigured secret **fails closed** with HTTP 503 and does not consume the visitor's token. The secret key exists only in the server environment.

**Setup:** in the Cloudflare dashboard open *Turnstile → Add widget*, add your hostname, choose *Managed*, copy the **site key** into `TURNSTILE_SITE_KEY` and the **secret key** into `TURNSTILE_SECRET_KEY`. For local work `.env.example` uses Cloudflare's public always-pass test keys; production refuses to start with them. The Turnstile calls are tested with a fake provider; the live Cloudflare round trip has not been exercised from this environment.

## 13. Security features
CSRF tokens (signed, session-bound) plus same-origin checks on all writes · strict Content-Security-Policy with per-request nonces (no inline scripts, no `unsafe-eval`) · `X-Frame-Options`, `nosniff`, Referrer-Policy, Permissions-Policy, HSTS in production · `no-store` on private pages · allow-list CORS for `/api/*` (default: none) · DB-backed rate limiting that works across workers · parameterised SQL via SQLAlchemy · output escaping (tested with stored XSS payloads) · CSV formula-injection neutralised in exports · upload validation (extension, size, binary sniff, content-addressed names, path traversal impossible) · safe error pages (no stack traces, no connection details) · request IDs · no passwords or tokens in logs (tested) · production configuration validation (refuses weak secrets, insecure cookies, disabled CAPTCHA, wildcard CORS) · `pip-audit` of `requirements.txt`: no known vulnerabilities. Secrets are never committed (`.gitignore`, a repository scan test, `.env.example` placeholders only).

## 14. Environment setup
Copy `.env.example` to `.env` and adjust. Key variables: `APP_ENV`, `DATABASE_URL`, `SECRET_KEY` (32+ random characters), `TURNSTILE_SITE_KEY`, `TURNSTILE_SECRET_KEY`, `UPLOAD_DIR`, `CORS_ALLOWED_ORIGINS`, `TRUSTED_PROXY_HOPS`. Every setting is documented in `.env.example` (a test enforces this). Load the file with your shell or process manager; the application reads real environment variables.

## 15. Local installation
```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt                       # add -r requirements-spark.txt for PySpark
docker compose up -d db                               # or any PostgreSQL 14+; see .env.example for the URL
cp .env.example .env                                  # then export its variables (or use your IDE / direnv)
python manage.py migrate
python manage.py create-user --email you@example.com --name "Your Name" --admin
python manage.py run                                  # http://127.0.0.1:5000
```
The original SQLite demo (`python manage.py build`) is only needed if you want to regenerate its data; `data/campaign.db` is included.

## 16. Database migrations
```bash
python manage.py migrate                 # alembic upgrade head
alembic revision --autogenerate -m "Describe the change"   # after editing unified/models.py
alembic upgrade head | alembic downgrade -1 | alembic current
```
The migration is applied by the test-suite to a fresh database, and a test compares the models with the migrated schema (`alembic check` equivalent). Destructive changes (drops, type changes) must be reviewed by hand before applying to real data.

## 17. Data import
| Where | What |
|---|---|
| YouTube sentiment | classified comments CSV; video metadata CSV; aggregated results CSV |
| Ad campaigns | generate dataset; import campaign dataset CSV; import daily performance CSV |
| CLI | `import-comments`, `generate-dataset` (any size, no web limits) |

Every import: validates type, size and columns; reads in chunks; validates each row; **reports** every rejected or duplicate row with its row number and reason (also downloadable as CSV); runs in one transaction (all accepted rows or none); records an import job with a SHA-256 of the file; and **refuses an identical file imported twice**. Overlapping files only add new rows. Original files are kept under `UPLOAD_DIR`. See *Import history* in the app.

Processing 10 million records: `python manage.py generate-dataset --email you@example.com --records 10000000` (about 1 GB file). Measured on a 1-core machine: the same command with 1,000,000 records finished in 19 s end to end; generating and chunk-aggregating 10,000,000 rows separately took about 47 s and 19 s. The file stays on disk; PostgreSQL receives the same ~36,500 daily rows (the 10M import itself was not run through the database).

## 18. Testing
```bash
export REQUIRE_POSTGRES=1        # fail instead of skipping if PostgreSQL is unreachable
export TEST_ADMIN_DATABASE_URL=postgresql://user:pass@127.0.0.1:5432/postgres   # a role allowed to create databases
python -m pytest -q
```
Last full run in this environment (PostgreSQL 16, Python 3.12): **243 passed in 122 s**.

| Suite | Tests | Covers |
|---|---:|---|
| `test_unified_database.py` | 14 | connectivity, migrations vs models, FK/CHECK/unique constraints, cross-owner rejection, cascades, persistence |
| `test_project1.py` | 22 | import, validation, duplicates, atomicity, analytics, history, **real 2,600-comment export** |
| `test_project2.py` | 28 | datasets, campaigns, creatives, performance, optimisation (limits respected), benchmarks |
| `test_unified_analytics.py` | 7 | explicit mappings only, observed values, overlap check |
| `test_auth.py` | 25 | registration, hashing, login, logout, expiry, lockout, CSRF |
| `test_captcha.py` | 22 | verification, replay, outages, endpoint enforcement |
| `test_authorization.py` | 22 | login wall on every route, IDOR across all resources, mass assignment, admin-only |
| `test_security.py` | 36 | headers, cookies, CORS, rate limits, SQL injection, XSS, uploads, errors, logging, configuration |
| `test_deployment.py` | 11 | health/readiness, production-mode flow, restart persistence, hosting files, secret scan |
| original suites | 56 | the Campaign Intelligence tests (all still passing), now running behind authentication |

A mutation check broke seven security controls one at a time (ownership check, CSRF, CAPTCHA call, logout revocation, owner scoping, login wall, password hashing); the suite caught all seven.

## 19. Deployment
A Render blueprint (`render.yaml`), `wsgi.py`, `gunicorn.conf.py` and `/healthz` (liveness) and `/readyz` (database) endpoints are included. The full procedure, Cloudflare setup, backup strategy and the verification checklist are in [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md). **Status: pending your account actions and approval.**

## 20. API documentation
Read-only JSON API; cookie-authenticated (sign in first); every query is scoped to the signed-in user; unauthenticated calls return 401 and other users' IDs return 404.

| Endpoint | Returns |
|---|---|
| `GET /api/v1/me` | current user (no password data) |
| `GET /api/v1/videos` | your videos with latest analysis |
| `GET /api/v1/videos/<id>/sentiment?grain=month` | distribution, trend, engagement |
| `GET /api/v1/campaigns?dataset=<id>&platform=Google` | campaigns with observed totals and KPIs |
| `GET /api/v1/campaigns/<id>` | campaign and monthly series |
| `GET /api/v1/optimizations` | optimisation history (`kind: "model estimate"`) |
| `GET /api/v1/unified/<mapping id>` | combined sentiment and performance (`kind: "observed"`, with caveats) |
| `GET /healthz`, `GET /readyz` | public liveness and readiness |

Writes happen through the web forms (CSRF-protected). Errors are JSON `{"error": "...", "fields": {...}}` with 401/403/404/409/422/429/503.

## 21. Screenshots
No screenshots are included: this application's interface could not be captured in the environment it was built in, and no mock-ups were fabricated. After starting the app, capture the following into `docs/screenshots/`: Login (with Turnstile), Register, YouTube sentiment video page, Ad campaigns overview, Campaign detail with the simulated preview, Optimization run, Combined view, Import details. The original Campaign Intelligence screenshots are referenced in `docs/CAMPAIGN_INTELLIGENCE.md`.

## 22. Known limitations
- **Not deployed**; the live Cloudflare Turnstile round trip and a real public deployment are unverified.
- The interface was tested through rendered HTML and the Flask test client, not visually in a browser; responsive layout relies on the existing CSS.
- No e-mail verification, password reset or multi-factor authentication.
- Default rate limits are per IP and per user; behind a proxy set `TRUSTED_PROXY_HOPS` correctly or all visitors look like one IP.
- The legacy Campaign Intelligence demo data stays in a bundled read-only SQLite file instead of PostgreSQL (a full port would rewrite its pandas/SQL views).
- Free hosting tiers have ephemeral disks and time-limited databases: uploaded files may disappear on restart (the imported data stays in PostgreSQL), and the web interface limits generated datasets to 1,000,000 records.
- Project 2's engine is a vendored snapshot in `ad_engine/`; fixes must be copied between repositories.
- Benchmarks and optimisation run inside web requests; very long jobs need a task queue.
- The optimiser's projections are model estimates from simulated history, with no confidence intervals.
- The root `app.py` and `src/` are stale leftovers of an earlier Streamlit version and are not used.

## 23. Future improvements
E-mail verification and password reset; TOTP two-factor authentication; a background job queue for imports and benchmarks; object storage (S3-compatible) for uploaded files; a single shared package for the Project 2 engine; optional automatic campaign-video suggestions that stay *suggestions* until confirmed; confidence intervals for optimisation; scheduled database backups to external storage.
