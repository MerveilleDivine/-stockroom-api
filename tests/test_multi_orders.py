from test_inventory import parallel, product


def reserve(client, items, key='multi'):
    return client.post('/orders', json={'items': [{'sku': sku, 'quantity': qty} for sku, qty in items]},
                       headers={'Idempotency-Key': key})


def restock(client, sku, quantity, key='replenish'):
    return client.post(f'/products/{sku}/restock', json={'quantity': quantity}, headers={'Idempotency-Key': key})


def available(client, sku):
    return client.get(f'/products/{sku}').json()['stock']


def history(client, sku, **params):
    response = client.get(f'/products/{sku}/movements', params=params)
    assert response.status_code == 200
    return response.json()


def test_atomic_multi_order_and_cancellation(client):
    product(client, 10, 'A')
    product(client, 3, 'B')
    result = reserve(client, [('A', 2), ('B', 4)])
    assert result.json() == {'error': 'insufficient_stock'}
    assert available(client, 'A') == 10
    assert len(history(client, 'A')) == 1
    assert reserve(client, [('A', 2), ('missing', 1)]).status_code == 404
    result = reserve(client, [('B', 3), ('A', 2)])
    assert result.status_code == 201, result.text
    assert result.json()['items'] == [{'sku': 'A', 'quantity': 2}, {'sku': 'B', 'quantity': 3}]
    assert reserve(client, [('A', 2), ('B', 3)]).json() == result.json()
    assert reserve(client, [('A', 1), ('B', 3)]).status_code == 409
    assert (available(client, 'A'), available(client, 'B')) == (8, 0)
    url = f"/orders/{result.json()['id']}/cancel"
    responses = parallel(4, lambda _: client.post(url))
    assert all(r.status_code == 200 for r in responses)
    assert (available(client, 'A'), available(client, 'B')) == (10, 3)
    assert [m['delta'] for m in history(client, 'A')] == [10, -2, 2]


def test_competing_multi_orders_and_reversed_input(client):
    product(client, 3, 'A')
    product(client, 3, 'B')
    responses = parallel(6, lambda i: reserve(client, [('A', 1), ('B', 1)][::(-1 if i % 2 else 1)], str(i)))
    assert sorted(r.status_code for r in responses) == [201] * 3 + [409] * 3
    assert available(client, 'A') == available(client, 'B') == 0
    assert sum(m['delta'] for m in history(client, 'A')) == 0


def test_restock_idempotency_capacity_and_pagination(client):
    product(client, 999_999, 'A')
    assert reserve(client, [('A', 1)]).status_code == 201
    responses = parallel(4, lambda _: restock(client, 'A', 1))
    assert sorted(r.status_code for r in responses) == [200] * 3 + [201]
    assert len({r.json()['id'] for r in responses}) == 1
    assert restock(client, 'A', 2).json() == {'error': 'idempotency_conflict'}
    assert restock(client, 'A', 1, 'other').json() == {'error': 'stock_capacity_exceeded'}
    first = history(client, 'A', limit=2)
    second = history(client, 'A', after=first[-1]['id'])
    assert [m['delta'] for m in first + second] == [999_999, -1, 1]
    assert available(client, 'A') == 999_999
    assert client.get('/products/A/movements?limit=101').status_code == 422


def test_duplicate_lines_and_legacy_request_equivalence(client):
    product(client, 5, 'A')
    assert reserve(client, [('A', 1), ('A', 2)]).json() == {'error': 'duplicate_sku'}
    assert reserve(client, []).status_code == 422
    assert reserve(client, [('A', 1)] * 51).status_code == 422
    result = reserve(client, [('A', 2)])
    legacy = client.post('/orders', json={'sku': 'A', 'quantity': 2}, headers={'Idempotency-Key': 'multi'})
    assert legacy.status_code == 200 and legacy.json() == result.json()


def test_customer_cannot_restock_or_read_movements(client):
    product(client, 5, 'A')
    credentials = {'email': 'new@example.com', 'password': 'long-test-password'}
    assert client.post('/auth/register', json=credentials).status_code == 202
    token = client.post('/auth/login', json=credentials).json()['access_token']
    client.headers['Authorization'] = f'Bearer {token}'
    assert restock(client, 'A', 1).status_code == 403
    assert client.get('/products/A/movements').status_code == 403


def test_concurrent_multi_order_retries_and_capacity_after_cancellation(client):
    product(client, 999_999, 'A')
    product(client, 10, 'B')
    responses = parallel(4, lambda _: reserve(client, [('A', 1), ('B', 2)]))
    assert sorted(r.status_code for r in responses) == [200] * 3 + [201]
    assert len({r.json()['id'] for r in responses}) == 1
    order_id = responses[0].json()['id']
    assert restock(client, 'A', 1).status_code == 201
    assert client.post(f'/orders/{order_id}/cancel').status_code == 200
    assert available(client, 'A') == 1_000_000
    assert available(client, 'B') == 10
    events = history(client, 'A')
    assert sum(m['delta'] for m in events) == 1_000_000
    assert all(m['created_at'] > 0 for m in events)
