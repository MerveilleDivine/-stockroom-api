# Stockroom API

I built Stockroom to explore a deceptively simple problem: what happens when two customers try to reserve the last item at the same time? A successful reservation should mean the stock is actually theirs, even when requests are repeated or a connection fails.

The application gives customers a way to reserve and cancel stock and gives administrators a way to manage inventory and inspect its movement history. I kept the architecture to one FastAPI service serving a browser workspace and REST API, with SQLite for local use and PostgreSQL for deployment.

[Try it locally](#run-locally) · [Engineering decisions](#engineering-design) · [Tests](#tests-and-verification)

## What I wanted to get right

- **Inventory consistency:** reservations, cancellations and stock movements must agree, including under concurrent requests.
- **Retry safety:** repeating an uncertain request should not create a second reservation or restock.
- **Access boundaries:** customers see their own reservations; administrative operations stay separate.
- **Operational recovery:** expired reservations release stock, and reconciliation detects discrepancies without silently modifying the ledger.

The implementation and tests are available here. I have also documented a deployment path that separates the lightweight portfolio environment from the requirements of an always-on service.

## Optional review workspace

Set `STOCKROOM_REVIEW_DEMO=1` on a single-worker deployment to enable `/demo`. It reuses the actual browser workspace and API with a fresh, synthetic SQLite database for each visitor. A temporary administrator can exercise inventory, reservations and movement history only in that isolated database; regular sign-in and PostgreSQL are unaffected. No shared credentials, external requests or permanent accounts are needed.

Sessions expire after 15 minutes or 120 API requests, whichever comes first. The process permits at most eight active sessions, initializes one at a time and rate-limits creation. Ending the demo, expiration or process shutdown disposes of sample data; reloading the page loses access to the prior session. Expired inactive sessions are reclaimed on subsequent requests. This optional review mode is not evidence of PostgreSQL concurrency behavior; see the PostgreSQL tests for that. Free-tier host sleep still applies.

## Run locally

Requires Python 3.11+ and SQLite 3.35+.

```sh
python -m venv .venv
```

Activate with `.venv\Scripts\activate` on Windows or `source .venv/bin/activate` on macOS/Linux.

```sh
python -m pip install -c constraints.txt -e ".[test]"
python -m stockroom migrate
python -m stockroom create-admin admin@example.com
python -m stockroom create-customer customer@example.com
python -m uvicorn stockroom.api:create_app --factory --log-config logging.json --no-access-log --no-proxy-headers
```

Passwords are requested interactively. Open [the workspace](http://127.0.0.1:8000/) or [API documentation](http://127.0.0.1:8000/docs). The default database is a local SQLite file. Do not expose this development server publicly.

## API

| Method | Path | Access |
|---|---|---|
| POST | /auth/login | Public; one-hour token |
| GET | /auth/me | Authenticated |
| POST | /auth/logout | Authenticated |
| GET | /products | Authenticated; SKU cursor |
| GET | /products/{sku} | Authenticated |
| POST | /products | Admin |
| POST | /products/{sku}/restock | Admin; idempotency key |
| GET | /products/{sku}/movements | Admin; cursor |
| POST | /orders | Authenticated; idempotency key |
| GET | /orders | Own reservations; ID cursor |
| GET | /orders/{id} | Owner or admin |
| POST | /orders/{id}/cancel | Owner or admin |
| GET | /health/live, /health/ready | Public |

Self-registration (`POST /auth/register`) is disabled by default; enable with `STOCKROOM_OPEN_REGISTRATION=1` for local development only. Login through the workspace or Swagger and use the returned bearer token for API calls.

Create a product with `{"sku":"A","name":"Cable","stock":10}`. Reserve with `{"items":[{"sku":"A","quantity":2}]}` and an `Idempotency-Key` header. The first request returns 201; a matching retry returns 200 with the same order ID and current status. Conflicting reuse returns 409. Replenishment takes `{"quantity":10}` and its own key. Cancellation is safe to repeat.

## Engineering design

- Conditional SQL updates prevent overselling. Multi-product reservations, cancellation and stock movement records commit atomically. Product locks use canonical SKU ordering.
- Database constraints enforce nonnegative stock, capacity, valid states and unique request keys. Reservations support 50 distinct products; inventory capacity is one million units per product.
- New reservations expire after 15 minutes. A bounded external task releases them; legacy reservations retain their status and can be cancelled by an admin.
- Customer accounts are limited to 10 active reservations, 1,000 reserved units and 30 reservation attempts per minute; cancellation remains available when this budget is exhausted. Quota checks serialize new requests for the same account. Administrators are exempt from these customer limits. The limits mitigate abuse but do not guarantee fairness for scarce products.
- Authentication uses Argon2id, hashed opaque session tokens, five retained active sessions per account and server-enforced roles. Password hashing occurs outside database transactions. A per-process semaphore bounds hashing to two operations.
- The HTML/CSS/JavaScript workspace uses text-safe rendering and CSP. Tokens remain in memory; unresolved mutation keys and payloads are saved in account-scoped sessionStorage until a definitive response. Re-login or reload in the same tab recovers the request. Closing the tab may lose recovery state; check history before repeating uncertain writes.
- Known rollback-safe database failures receive bounded retries. Ambiguous connection failures are not automatically retried. PostgreSQL uses five connections per process, no overflow and a five-second pool wait.

## Tests and verification

```sh
python -m pip install -c constraints.txt -e ".[test,quality]"
python -m pytest -q -m 'not browser'
ruff check src tests
mypy src/stockroom
coverage run --source=stockroom -m pytest -q -m 'not browser'
coverage report --show-missing
```

The test suite includes concurrency, ownership, schema migrations, model-based checks (three reproducible seeds of 48 operations), transaction fault injection, resource limits and SQL query budgets.

For PostgreSQL, install `.[test,postgres]` and set `TEST_POSTGRES_URL` to an isolated test database. Tests create and remove unique schemas; the test role requires schema creation permission.

Browser tests use headless Chromium and a real disposable Uvicorn server:

```sh
python -m pip install -c constraints.txt -e ".[test,browser]"
python -m playwright install --only-shell chromium
STOCKROOM_BROWSER_TESTS=1 python -m pytest -q -m browser
```

Set `$env:STOCKROOM_BROWSER_TESTS="1"` on PowerShell. CI runs two jobs, with backend checks before Chromium setup. No browser binaries or artifacts are committed. The pinned dependency graph is audited with pip-audit after browser checks. The dependency constraints pin versions but are not a hash-verified lock.

An opt-in in-process benchmark uses disposable SQLite data and a bounded thread pool:

```sh
python scripts/benchmark.py --requests 80 --workers 4
```

Results are not production network-capacity guarantees.

## Deployment and operations

Install `.[postgres]`, set `DATABASE_URL` to a `postgresql+psycopg://` connection string, then run migrations once before starting workers. Startup rejects outdated schemas. Back up existing data before upgrades; destructive downgrades and automatic adoption of pre-Alembic databases are unsupported. Legacy movement history begins with the opening available balance at migration, not reconstructed past events.

Start with one API process behind TLS and a trusted reverse proxy. Configure connection/header/body limits, timeouts and edge abuse protection. The application caps bodies at 32 KiB and body reads at 10 seconds. Authentication limits use shared fixed-window counters (30 attempts per peer, 10 per identifier per minute); targeted identifier-budget exhaustion remains possible. Request logs omit credentials, raw paths and SQL parameters. Session revocation takes effect on subsequent authentication, not on already-authorized in-flight requests.

Schedule these commands on the hosting platform:

| Frequency | Command |
|---|---|
| Every minute | `python -m stockroom expire-reservations --limit 100` |
| Every 15 minutes | `python -m stockroom cleanup --limit 1000` |
| On demand / maintenance | `python -m stockroom reconcile` |

Expiry isolates individual failures and returns a nonzero exit status if any fail. Monitor scheduler execution and alert on failures, repeated full batches or overdue reservations. Reconciliation checks ledger balance and active reserved units in one SQL snapshot, returning up to 100 discrepancies without modifying data. Its aggregate scan is intended for maintenance, not request handling.

Retain orders and movement records while their idempotency keys and audit history are required. No automatic deletion is performed; a future archival policy must preserve replay semantics and opening balances. Monitor database size and backups. I keep registration closed and provision accounts explicitly; public self-service registration would include mailbox verification and recovery.

Stockroom is a reservation system, not a payment or fulfillment platform. Production deployment requires verified CI, scheduler execution, TLS and operational limits.

### Lightweight portfolio deployment

The optional Render blueprint uses one free web service in Frankfurt, one API worker and an externally provisioned PostgreSQL database. Supply DATABASE_URL as a secret; do not commit it. The startup command applies versioned migrations before serving traffic. Use a single deployment instance, not concurrent migration processes. Registration stays disabled; provision accounts privately through the CLI. The live health probe does not query the database.

STOCKROOM_DEMO_MAINTENANCE=1 runs one bounded expiry/cleanup pass at startup, then expiry every minute and cleanup every fifteen minutes while the process is awake. Failed passes are logged and retried at later ticks. Shutdown waits for any in-progress pass. There is no separate worker, cron service, or external uptime ping. This design keeps the portfolio environment economical. Because the service can sleep, expiration is best-effort while it is awake; an always-on deployment uses the independent scheduler for predictable expiration. Use the external scheduler described above for an always-on deployment and disable demo maintenance in that environment. Keep the database on an isolated project and review compute quotas and logs. Configure trusted proxy IPs before relying on per-client peer limits; the default no-proxy-headers setting intentionally avoids trusting spoofable forwarded headers but can share a peer budget behind a reverse proxy.
