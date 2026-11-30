import asyncio
from contextlib import contextmanager

from fastapi.testclient import TestClient
from sqlalchemy import event

from stockroom import auth, service
from stockroom.api import create_app
from stockroom.http_limits import MAX_BODY_BYTES, RequestLimits
from stockroom.schemas import OrderCreate
from test_inventory import product, order


@contextmanager
def statements(db):
    seen = []
    engine = db.get_bind()
    def record(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)
    event.listen(engine, 'before_cursor_execute', record)
    try:
        yield seen
    finally:
        event.remove(engine, 'before_cursor_execute', record)


def test_read_paths_use_one_query(client, database):
    product(client)
    order_id = order(client).json()['id']
    with database() as db:
        with statements(db) as queries:
            existing = service.get_order(db, order_id, None)
            assert len(existing.items) == 1
        assert len(queries) == 1
        owner = existing.owner_id
    with database() as db:
        with statements(db) as queries:
            previous, created = service.reserve(db, OrderCreate(sku='SKU-1', quantity=3), 'request-1', owner)
            assert not created and previous.id == order_id
        assert len(queries) == 1
    with database() as db:
        with statements(db) as queries:
            page = service.movements(db, 'SKU-1', 0, 100)
            assert len(page) == 2
        assert len(queries) == 1
        assert service.movements(db, 'SKU-1', page[-1].id, 100) == []
    assert client.get('/products/missing/movements').status_code == 404


def test_large_body_rejected_before_authentication(anonymous, database):
    response = anonymous.post('/auth/login', content=b'x' * (MAX_BODY_BYTES + 1),
                              headers={'Content-Type': 'application/json'})
    assert response.status_code == 413
    assert response.json() == {'error': 'request_too_large'}
    with database() as db:
        from stockroom.models import AuthAttempt
        from sqlalchemy import select
        assert db.scalar(select(AuthAttempt)) is None


def test_chunked_body_is_bounded():
    async def run():
        sent = []
        chunks = iter([{'type': 'http.request', 'body': b'x' * MAX_BODY_BYTES, 'more_body': True},
                       {'type': 'http.request', 'body': b'x', 'more_body': True}])
        async def receive():
            return next(chunks)
        async def send(message):
            sent.append(message)
        async def downstream(*args):
            raise AssertionError('oversized input reached the application')
        await RequestLimits(downstream)({'type': 'http', 'headers': []}, receive, send)
        assert sent[0]['status'] == 413
    asyncio.run(run())


def test_response_headers_and_exact_limit(anonymous):
    for response in (anonymous.get('/health/live'), anonymous.get('/auth/me'),
                     anonymous.post('/auth/login', content=b' ' * MAX_BODY_BYTES,
                                    headers={'Content-Type': 'application/json'})):
        assert response.headers['Cache-Control'] == 'no-store'
        assert response.headers['X-Content-Type-Options'] == 'nosniff'
    assert response.status_code == 422  # At the limit: JSON validation, not size rejection.


def test_registration_disabled_by_default(database_url, database, monkeypatch):
    monkeypatch.delenv('STOCKROOM_OPEN_REGISTRATION', raising=False)
    with TestClient(create_app(database_url)) as app:
        response = app.post('/auth/register', json={'email': 'new@example.com', 'password': 'long-test-password'})
        assert response.status_code == 403
        assert response.json() == {'error': 'registration_disabled'}
        assert app.post('/auth/login', json={'email': 'admin@example.com', 'password': 'test-password-long'}).status_code == 200


def test_hash_capacity_returns_retryable_error(anonymous, monkeypatch):
    monkeypatch.setattr(auth, 'HASH_WAIT_SECONDS', 0)
    for _ in range(auth.HASH_CONCURRENCY):
        assert auth._hash_slots.acquire(blocking=False)
    try:
        response = anonymous.post('/auth/login', json={'email': 'admin@example.com', 'password': 'test-password-long'})
        assert response.status_code == 503
        assert response.json() == {'error': 'authentication_busy'}
        assert response.headers['Retry-After'] == '1'
    finally:
        for _ in range(auth.HASH_CONCURRENCY):
            auth._hash_slots.release()
    assert anonymous.post('/auth/login', json={'email': 'admin@example.com', 'password': 'test-password-long'}).status_code == 200
