# Stockroom API

A Python service for reserving inventory without overselling, even when multiple clients submit orders at the same time. It handles retries, cancellations, account ownership and revocable login sessions.

## Run locally

Requires Python 3.11+ and SQLite 3.35+ (included with typical current Python builds).

```sh
python -m venv .venv
```

Activate with `.venv\Scripts\activate` on Windows or `source .venv/bin/activate` on macOS/Linux.

```sh
python -m pip install -c constraints.txt -e ".[test]"
python -m stockroom migrate
python -m stockroom create-admin admin@example.com
python -m uvicorn stockroom.api:create_app --factory --reload --log-config logging.json --no-access-log --no-proxy-headers
```

The administrator command prompts for a password, not a command-line secret. Open [the API documentation](http://127.0.0.1:8000/docs). Log in through `/auth/login`, copy the returned access token, and paste it into the Swagger **Authorize** dialog. Use a separate account via `/auth/register` to exercise customer permissions. The default database is a local SQLite file. Do not expose this development server publicly.

## API

| Method | Path | Access |
|---|---|---|
| POST | `/auth/register` | Public; returns 202 for valid new or existing customer emails |
| POST | `/auth/login` | Public; returns a one-hour bearer token |
| GET | `/health/live` | Public; process liveness |
| GET | `/health/ready` | Public; database connectivity |
| GET | `/auth/me` | Authenticated account |
| POST | `/auth/logout` | Authenticated; revokes current token |
| POST | `/products` | Administrator |
| GET | `/products/{sku}` | Authenticated account |
| POST | `/orders` | Authenticated; reserve stock with `Idempotency-Key` |
| GET | `/orders/{id}` | Owner or administrator |
| POST | `/orders/{id}/cancel` | Owner or administrator |

Register and log in with `{"email":"customer@example.com","password":"a-long-unique-password"}` (use a unique password in practice). Pass `Authorization: Bearer <token>` on protected requests. Create a product as admin with `{"sku":"SKU-1","name":"USB cable","stock":10}`. Then submit `{"sku":"SKU-1","quantity":3}` to `/orders` with `Idempotency-Key: reservation-1`. The first request returns 201; a matching retry returns 200 with the same order ID and its current status. Reusing the key with a different payload returns 409. Keys are scoped to accounts. An unsuccessful reservation does not retain its key. A cancelled order is not reactivated by retrying its original request.

## Design

- A unique database constraint enforces request-key uniqueness per account. The order and stock change are in a single transaction.
- Stock is decremented with a conditional SQL update, not a read-modify-write sequence. The predicate is `stock >= quantity`; zero updated rows means insufficient stock.
- Cancellation uses a conditional status transition and restores stock in the same transaction. A second cancellation cannot restore stock twice.
- Database checks reject negative inventory, invalid order states, and non-positive quantities. Order ownership is enforced in the read and update predicates; unauthorized users receive 404.
- Passwords are hashed using Argon2id. Opaque random session tokens are stored as SHA-256 digests, expire after one hour and can be individually revoked. Login returns generic credential errors and validation errors do not echo raw input values. Password verification is outside the database transaction; an atomic credential-state check precedes session creation. Registration returns a generic 202 for valid new or existing emails, without replacing an existing password.
- FastAPI handles HTTP concerns, the service module owns transactions and business rules, and SQLAlchemy models define persistence. Authentication uses a separate read-only session so it does not accidentally start the business transaction.

## Database migrations

Alembic migrations are packaged with the application. Apply them explicitly before starting the API. Startup refuses an outdated or unversioned schema; it does not modify tables.

The first revision creates inventory tables; the second introduces accounts and sessions; the third creates shared authentication rate-limit counters. Existing reservations in a **versioned** first-revision database retain their stock and status and are assigned to a disabled legacy account. Administrators may manage them, but ordinary customers cannot claim them. Destructive downgrades are intentionally unsupported; back up the database before migrating.

The original pre-Alembic (0.1) SQLite database is not automatically adopted: for disposable development data, use a new database file. If it contains important data, back it up and arrange a verified import or migration rather than stamping or deleting it blindly.

For PostgreSQL, install `.[postgres]` and set `DATABASE_URL` to a `postgresql+psycopg://` URL. Run migrations once before starting workers. Do not run competing migration processes.

## Tests

```sh
python -m pytest -q
```

The suite exercises the real HTTP interface and database, including concurrent reservations, duplicate requests, cancellations, rollback, invalid input, role restrictions, cross-account isolation, session expiry/revocation, password hashing and migration preservation/schema parity. No external API or credentials are required for SQLite tests.

Set `TEST_POSTGRES_URL` to a dedicated PostgreSQL **test** database URL and install `.[test,postgres]` to run the same suite against PostgreSQL. Tests create and remove unique schemas; the test role needs permission to create schemas. CI defines SQLite and PostgreSQL jobs and a quality job. PostgreSQL execution remains unverified locally. The constraints file pins the locally exercised dependency graph and separately pins PostgreSQL and Windows additions; it is not a hash-verified or platform-resolved lock.

Run the quality checks after installing `.[test,quality]` with `-c constraints.txt`: `ruff check src tests` and `mypy src/stockroom`. Both are required CI steps; they were not executable in the local release environment.

## Operations and security boundaries

- Login and registration have independent fixed 60-second windows. Each peer can attempt 30 requests per window and each normalized email 10; all attempts count. A shared database upsert prevents concurrent workers from bypassing a counter. Rejected requests return 429 with `Retry-After`. These limits are basic abuse controls, not distributed denial-of-service protection. An attacker can intentionally exhaust another account's identifier budget. Behind a reverse proxy, configure Uvicorn's trusted proxy IPs explicitly; never trust arbitrary forwarded headers.
- `python -m stockroom cleanup` deletes expired sessions across all accounts and obsolete rate-limit counters. Schedule this command periodically (for example, every 15 minutes) in the deployment environment. No in-process scheduler is started by the API.
- Inventory operations retry at most three times for known rollback-safe PostgreSQL serialization/deadlock errors or SQLite busy/locked errors, after rolling back. Ambiguous connection failures are not retried automatically. Clients should reuse the same idempotency key after uncertain reservation outcomes. Other database errors are sanitized and logged without SQL parameters.
- Request logs contain a generated request ID, route template, method, status and duration, not request bodies, query strings, tokens or passwords. Use the supplied logging configuration and disable raw Uvicorn access logs. Health endpoints support process and database probes.
- Revocation applies to requests authenticated after the logout commits; an already-authorized in-flight operation may complete. This is an explicit request-start authorization policy, not immediate cancellation of in-flight operations.
- Email syntax is validated without DNS lookups, but mailbox ownership is not verified. Identical registration responses reduce direct account disclosure; registration followed by login can still reveal whether a newly chosen password worked. Public registration must not be exposed until mailbox verification or invitation-only provisioning is implemented.

## Scope and deployment limits

Single-product reservations, cancellation, customer registration, role authorization and migrations are implemented. Before public deployment, complete email verification and account recovery, configure TLS and trusted proxies, schedule cleanup, and verify PostgreSQL concurrency, dependency installation and CI checks. The fixed-window limiter should be supplemented by edge abuse protection and resource limits. Multi-product orders, inventory replenishment, audit events and load testing are not implemented yet.
