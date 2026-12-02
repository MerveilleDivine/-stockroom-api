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

The administrator command prompts for a password, not a command-line secret. Open [the Stockroom workspace](http://127.0.0.1:8000/) or [the API documentation](http://127.0.0.1:8000/docs). Log in through `/auth/login`, copy the returned access token, and paste it into the Swagger **Authorize** dialog. Provision a separate account with `python -m stockroom create-customer customer@example.com` to exercise customer permissions. Open registration is off by default; for local development only, set `STOCKROOM_OPEN_REGISTRATION=1` before starting the API (PowerShell: `$env:STOCKROOM_OPEN_REGISTRATION="1"`). The default database is a local SQLite file. Do not expose this development server publicly.

## API

| Method | Path | Access |
|---|---|---|
| POST | `/auth/register` | Disabled by default; opt-in development registration returns 202 for valid new or existing emails |
| POST | `/auth/login` | Public; returns a one-hour bearer token |
| GET | `/health/live` | Public; process liveness |
| GET | `/health/ready` | Public; database connectivity |
| GET | `/auth/me` | Authenticated account |
| POST | `/auth/logout` | Authenticated; revokes current token |
| POST | `/products` | Administrator |
| GET | `/products?after=&limit=20` | Authenticated; SKU cursor, up to 50 products |
| GET | `/products/{sku}` | Authenticated account |
| POST | `/products/{sku}/restock` | Administrator; requires `Idempotency-Key` |
| GET | `/products/{sku}/movements?after=0&limit=50` | Administrator; paginated movement history |
| POST | `/orders` | Authenticated; reserve stock with `Idempotency-Key` |
| GET | `/orders?after=&limit=10` | Authenticated; own reservations, ID cursor, up to 20 orders |
| GET | `/orders/{id}` | Owner or administrator |
| POST | `/orders/{id}/cancel` | Owner or administrator |

After provisioning an account (or enabling development registration), log in with `{"email":"customer@example.com","password":"a-long-unique-password"}` (use a unique password in practice). Pass `Authorization: Bearer <token>` on protected requests. Create a product as admin with `{"sku":"SKU-1","name":"USB cable","stock":10}`. Then submit `{"sku":"SKU-1","quantity":3}` to `/orders` with `Idempotency-Key: reservation-1`. For multiple products, send `{"items":[{"sku":"SKU-1","quantity":3},{"sku":"SKU-2","quantity":1}]}`. Orders accept up to 50 distinct SKUs and normalize item ordering for retries. The first request returns 201; a matching retry returns 200 with the same order ID and its current status. Reusing the key with a different payload returns 409. Keys are scoped to accounts. An unsuccessful reservation does not retain its key. A cancelled order is not reactivated by retrying its original request.

## Design

- A unique database constraint enforces request-key uniqueness per account. The order and stock change are in a single transaction.
- Stock is decremented with a conditional SQL update, not a read-modify-write sequence. The predicate is `stock >= quantity`; zero updated rows means insufficient stock.
- Cancellation uses a conditional status transition and restores stock in the same transaction. A second cancellation cannot restore stock twice.
- Database checks reject negative inventory, invalid order states, and non-positive quantities. Order ownership is enforced in the read and update predicates; unauthorized users receive 404.
- Passwords are hashed using Argon2id. Opaque random session tokens are stored as SHA-256 digests, expire after one hour and can be individually revoked. Login returns generic credential errors and validation errors do not echo raw input values. Password verification is outside the database transaction; an atomic credential-state check precedes session creation. Registration returns a generic 202 for valid new or existing emails, without replacing an existing password.
- FastAPI handles HTTP concerns, the service module owns transactions and business rules, and SQLAlchemy models define persistence. Authentication uses a separate read-only session so it does not accidentally start the business transaction.

Replenish inventory with `{"quantity": 10}` and an `Idempotency-Key` scoped to the product. Available plus reserved stock is capped at one million units per product, so cancellation always has capacity to restore reserved units. Reservation and cancellation acquire product locks in Python-sorted SKU order, independent of database collation, and update all items atomically. Inventory movements are committed with their stock changes; the opening movement reflects the available stock at migration, not reconstructed historical events. Movement timestamps are UTC Unix seconds. History is cursor-paginated (maximum 100 rows per request). New reservations expire after 15 minutes. The expiry task runs outside the API; no message broker or permanently running worker is required.

## Background reservation expiry

Run this command once per minute using the deployment platform's scheduler:

```sh
python -m stockroom expire-reservations --limit 100
```

Each invocation scans at most 100 due reservations using an indexed deadline, then completes each in its own transaction. The conditional `reserved` → `cancelled` transition, inventory restoration and movement history commit together. Concurrent invocations and customer cancellation cannot release stock twice. A failed or interrupted transaction leaves the reservation available for the next invocation; committed work is not repeated. The API returns `expires_at` for newly created reservations and `expired_at` when the expiry task cancels one (UTC Unix seconds). Manual cancellation has no `expired_at`. Retrying an order returns its existing status and original deadline. Historical reservations are not given a retroactive deadline.

This task is deliberately specialized, not a generic message queue: no Redis, Celery, polling loop, extra job table or external side effects. Expiration is eventual, not a hard real-time guarantee; delayed scheduling or a backlog can hold inventory beyond the deadline. The deployment must run the scheduler; if it is down, a later run catches up in bounded batches. Monitor the scheduler's exit status and execution frequency. Keep the existing authentication cleanup schedule separate.

## Database migrations

Alembic migrations are packaged with the application. Apply them explicitly before starting the API. Startup refuses an outdated or unversioned schema; it does not modify tables.

The first revision creates inventory tables; the second introduces accounts and sessions; the third creates shared authentication rate-limit counters; the fourth normalizes order items, records reserved stock and initializes movement history; the fifth adds reservation deadlines and an index for due work. Pre-existing reservations have no deadline and are not automatically cancelled. Existing reservations in a **versioned** first-revision database retain their stock and status and are assigned to a disabled legacy account. Administrators may manage them, but ordinary customers cannot claim them. Destructive downgrades are intentionally unsupported; back up the database before migrating.

The original pre-Alembic (0.1) SQLite database is not automatically adopted: for disposable development data, use a new database file. If it contains important data, back it up and arrange a verified import or migration rather than stamping or deleting it blindly.

For PostgreSQL, install `.[postgres]` and set `DATABASE_URL` to a `postgresql+psycopg://` URL. Run migrations once before starting workers. Do not run competing migration processes.

## Tests

```sh
python -m pytest -q
```

The suite exercises the real HTTP interface and database, including concurrent reservations, duplicate requests, cancellations, rollback, invalid input, role restrictions, cross-account isolation, session expiry/revocation, password hashing and migration preservation/schema parity. No external API or credentials are required for SQLite tests.

The model-based tests in `tests/test_properties.py` run three reproducible seeds of 48 operations each through the API. An independent in-memory model checks available and reserved stock, order state, expiration timestamps, ledger balances and movement uniqueness after each operation. Fault-injection cases flush real database writes and then fail before commit; they check that reservations, cancellations, expiry and replenishment roll back completely and can be retried. The tests use the Python standard library and existing pytest fixtures, with no additional runtime or test packages. The seeds are bounded rather than exhaustive and do not implement automatic shrinking.

Run only these focused checks with `python -m pytest -q tests/test_properties.py`.

Set `TEST_POSTGRES_URL` to a dedicated PostgreSQL **test** database URL and install `.[test,postgres]` to run the same suite against PostgreSQL. Tests create and remove unique schemas; the test role needs permission to create schemas. CI defines two jobs: SQLite with quality checks, and PostgreSQL. Superseded runs are cancelled; feature branch pushes do not duplicate pull-request runs. The SQLite, PostgreSQL, Ruff and MyPy jobs passed in CI for version 0.6.0; check the current workflow for the latest revision. The constraints file pins the locally exercised dependency graph and separately pins PostgreSQL and Windows additions; it is not a hash-verified or platform-resolved lock.

Run the quality checks after installing `.[test,quality]` with `-c constraints.txt`: `ruff check src tests` and `mypy src/stockroom`. Both are CI steps.

## Browser workspace

The single FastAPI service serves HTML, CSS and JavaScript from the installed Python package. There is no Node build, CDN, runtime UI library or separate hosting. Customers can browse a bounded catalog, reserve several products, view their own reservations and cancel them; administrators can create products, replenish stock and inspect inventory movements. Order pages are sorted by ID, not creation date. Administrators may look up individual reservations by ID, but the list always shows only their own orders.

Bearer tokens and unresolved mutation keys live only in browser memory. A lost response can be retried with the same key while the page remains open; reloading or closing the page loses that state and requires signing in again. Check reservation history or stock movements before repeating a previously uncertain action. Browser rendering uses text nodes for untrusted data and the workspace has a restrictive Content Security Policy. Use HTTPS in deployment (the browser requires a secure context for random request IDs).

The Chromium end-to-end test uses a real loopback Uvicorn server with disposable accounts and database. It covers administration, customer reservations, a lost committed response and idempotent retry, cancellation, ownership, mobile overflow and text-safe rendering. Run on a machine that allows loopback browser traffic:

```sh
python -m pip install -c constraints.txt -e ".[test,browser]"
python -m playwright install --only-shell chromium
STOCKROOM_BROWSER_TESTS=1 python -m pytest -q -m browser
```

On Windows PowerShell, set `$env:STOCKROOM_BROWSER_TESTS="1"` before the pytest command. An installed system Chromium can optionally be selected with `STOCKROOM_CHROMIUM_PATH`. The browser extra is not a runtime dependency. CI runs Chromium once in the SQLite job; the PostgreSQL job runs the API/database suite only. No videos, traces, browser binaries or screenshots are committed.

## Performance checks

The single-order and idempotent-replay queries join their bounded line collection (up to 50 items) in one SQL statement instead of loading it separately. Nonempty movement pages no longer perform a redundant product lookup; empty pages still distinguish unknown products from exhausted history. The tests assert the statement budget directly, excluding authentication, connection checks and transaction-control statements. Existing indexes cover movement pagination and due reservations; no new indexes or database tables are required.

Run an optional local benchmark after installing `.[test]`:

```sh
python scripts/benchmark.py --requests 80 --workers 4
```

This creates a temporary SQLite database, authenticates once, and competes for stock with a bounded thread pool (maximum 200 requests and 8 workers). It verifies expected successes, inventory conflicts and final stock, then reports elapsed time, throughput, median and p95 latency. The temporary database is removed. No external traffic or service is required. This is an in-process contention benchmark, not a network or production-capacity test; wall-clock results depend on the machine and other workloads. It is not run automatically in CI.

## Operations and security boundaries

- All HTTP request bodies are capped at 32 KiB before JSON validation, including streamed bodies. Normal responses and handled errors carry `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`. A reverse proxy must also enforce body/header limits, read timeouts and connection limits; the application does not prevent slow-client or distributed denial-of-service attacks.
- At most two password hash/verification operations run concurrently per API process; an operation waits up to two seconds and returns 503 with `Retry-After` if no slot is available. The limit preserves the existing Argon2 parameters and does not hold a database connection while waiting or hashing. Rate limits still count attempts rejected by this capacity guard. The cap is per process, not global. For a small deployment start with a single Uvicorn worker and set a measured edge concurrency limit.
- Login and registration have independent fixed 60-second windows. Each peer can attempt 30 requests per window and each normalized email 10; all attempts count. A shared database upsert prevents concurrent workers from bypassing a counter. Rejected requests return 429 with `Retry-After`. These limits are basic abuse controls, not distributed denial-of-service protection. An attacker can intentionally exhaust another account's identifier budget. Behind a reverse proxy, configure Uvicorn's trusted proxy IPs explicitly; never trust arbitrary forwarded headers.
- `python -m stockroom cleanup --limit 1000` deletes up to 1,000 expired sessions and up to 1,000 obsolete rate-limit counters per invocation, oldest first. Login also caps its expired-session cleanup. Schedule cleanup periodically (for example, every 15 minutes), and run more frequently if batches repeatedly hit the limit. No in-process scheduler is started by the API.
- Inventory operations retry at most three times for known rollback-safe PostgreSQL serialization/deadlock errors or SQLite busy/locked errors, after rolling back. Ambiguous connection failures are not retried automatically. Clients should reuse the same idempotency key after uncertain reservation outcomes. Other database errors are sanitized and logged without SQL parameters.
- Request logs contain a generated request ID, route template, method, status and duration, not request bodies, query strings, tokens or passwords. Use the supplied logging configuration and disable raw Uvicorn access logs. Health endpoints support process and database probes.
- Revocation applies to requests authenticated after the logout commits; an already-authorized in-flight operation may complete. This is an explicit request-start authorization policy, not immediate cancellation of in-flight operations.
- Email syntax is validated without DNS lookups, but mailbox ownership is not verified. Identical registration responses reduce direct account disclosure; registration followed by login can still reveal whether a newly chosen password worked. Open registration is disabled by default. Provision accounts via the local CLI; never set `STOCKROOM_OPEN_REGISTRATION=1` in a public deployment without mailbox ownership verification and additional abuse controls.

## Scope and deployment limits

Multi-product reservations, cancellation, opt-in customer registration, local account provisioning, role authorization and migrations are implemented. Before public deployment, configure TLS and trusted proxies, schedule cleanup and reservation expiry, and verify CI on the release revision. Keep registration disabled for a provisioned-account deployment; mailbox verification and recovery are required before opening self-service registration. The fixed-window limiter should be supplemented by edge abuse protection and resource limits. Production network load testing and general-purpose asynchronous event delivery are not implemented.

### Release hardening

Customer accounts are limited to 10 active reservations and 1,000 reserved units in total; retries of an existing idempotency key do not consume additional quota. Administrators are exempt. These limits reduce abuse but cannot guarantee fair distribution of scarce inventory. PostgreSQL uses five pooled connections per API process, with no overflow and a five-second pool wait. Request body reads have a ten-second deadline. The workspace stores only unresolved mutation keys and their payloads in account-scoped sessionStorage, not credentials or tokens; the same tab can recover a lost response after refresh or sign-in. Closing the tab may discard that recovery state. Expiry continues past individual failed orders, reports failures and exits nonzero; persistent failures require operator intervention. CI uses Ubuntu 24.04 and runs backend checks before installing Chromium.
