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
