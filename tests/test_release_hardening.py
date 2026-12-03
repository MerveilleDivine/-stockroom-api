import asyncio

from stockroom import http_limits, service
from stockroom.auth import create_user
from test_inventory import parallel, product, order, stock


def test_customer_quota_is_atomic_and_replay_still_works(client, database, monkeypatch):
    product(client, 20)
    with database() as db:
        create_user(db, 'quota@example.com', 'test-password-long')
    token = client.post('/auth/login', json={'email': 'quota@example.com', 'password': 'test-password-long'}).json()['access_token']
    client.headers['Authorization'] = f'Bearer {token}'
    monkeypatch.setattr(service, 'MAX_CUSTOMER_RESERVATIONS', 3)
    results = parallel(6, lambda i: order(client, f'quota-{i}', quantity=1))
    assert sorted(r.status_code for r in results) == [201] * 3 + [409] * 3
    assert stock(client) == 17
    winner = next(i for i, r in enumerate(results) if r.status_code == 201)
    assert order(client, f'quota-{winner}', quantity=1).status_code == 200
    assert client.post('/orders/' + results[winner].json()['id'] + '/cancel').status_code == 200
    assert order(client, 'replacement', quantity=1).status_code == 201


def test_customer_unit_quota(client, database, monkeypatch):
    product(client, 20)
    with database() as db:
        create_user(db, 'quota@example.com', 'test-password-long')
    token = client.post('/auth/login', json={'email': 'quota@example.com', 'password': 'test-password-long'}).json()['access_token']
    client.headers['Authorization'] = f'Bearer {token}'
    monkeypatch.setattr(service, 'MAX_CUSTOMER_RESERVED_UNITS', 4)
    assert order(client, 'first', quantity=3).status_code == 201
    assert order(client, 'second', quantity=2).json() == {'error': 'reservation_quota_exceeded'}
    assert stock(client) == 17


def test_slow_body_times_out(monkeypatch):
    monkeypatch.setattr(http_limits, 'BODY_TIMEOUT_SECONDS', 0)

    async def run():
        messages = []

        async def receive():
            await asyncio.sleep(10)
            return {'type': 'http.request', 'body': b'', 'more_body': False}

        async def send(message):
            messages.append(message)

        async def downstream(*args):
            raise AssertionError('slow body reached application')

        await http_limits.RequestLimits(downstream)({'type': 'http', 'headers': []}, receive, send)
        assert messages[0]['status'] == 408

    asyncio.run(run())


def test_active_sessions_are_bounded(database, monkeypatch):
    from stockroom import auth
    from sqlalchemy import func, select
    from stockroom.models import AccessSession

    monkeypatch.setattr(auth, 'MAX_ACTIVE_SESSIONS', 2)
    tokens = []
    for _ in range(3):
        with database() as db:
            tokens.append(auth.login(db, 'admin@example.com', 'test-password-long'))
    with database() as db:
        assert db.scalar(select(func.count()).select_from(AccessSession)) == 2
        assert auth.authenticate(db, tokens[-1]).role == 'admin'


def test_customer_reservation_budget(client, database, monkeypatch):
    from stockroom import limits

    product(client, 20)
    with database() as db:
        create_user(db, 'quota@example.com', 'test-password-long')
    token = client.post('/auth/login', json={'email': 'quota@example.com', 'password': 'test-password-long'}).json()['access_token']
    client.headers['Authorization'] = f'Bearer {token}'
    monkeypatch.setattr(limits, 'CUSTOMER_RESERVATION_LIMIT', 2)
    monkeypatch.setattr(limits, 'WINDOW_SECONDS', 86400)
    first = order(client, 'first', quantity=1)
    assert first.status_code == 201
    assert order(client, 'second', quantity=1).status_code == 201
    assert order(client, 'third', quantity=1).status_code == 429
    # Releasing inventory must remain possible when the reservation budget is exhausted.
    assert client.post('/orders/' + first.json()['id'] + '/cancel').status_code == 200
    assert stock(client) == 19


def test_reconciliation_detects_corruption_without_modifying_stock(client, database):
    from sqlalchemy import update
    from stockroom.models import Product
    from stockroom.reconciliation import discrepancies

    product(client, 20)
    assert order(client, quantity=3).status_code == 201
    with database() as db:
        assert discrepancies(db) == []
    with database() as db, db.begin():
        db.execute(update(Product).values(stock=16, reserved_stock=2))
    with database() as db:
        assert discrepancies(db) == [{'sku': 'SKU-1', 'stock': 16, 'reserved_stock': 2,
                                     'ledger_stock': 17, 'active_reserved': 3}]
    assert stock(client) == 16
