from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select, update

from stockroom.models import Movement, Order, Product
from stockroom.worker import expire_due


def reserve(client, key):
    response = client.post('/orders', json={'items': [{'sku': 'A', 'quantity': 2}, {'sku': 'B', 'quantity': 1}]}, headers={'Idempotency-Key': key})
    assert response.status_code == 201, response.text
    return response.json()


def setup_products(client):
    for sku in ('A', 'B'):
        assert client.post('/products', json={'sku': sku, 'name': sku, 'stock': 10}).status_code == 201


def test_due_boundary_and_replay(client, database):
    setup_products(client)
    order = reserve(client, 'one')
    deadline = order['expires_at']
    assert expire_due(database, now=deadline - 1) == 0
    assert expire_due(database, now=deadline) == 1
    assert expire_due(database, now=deadline + 1) == 0
    current = client.get('/orders/' + order['id']).json()
    assert current['status'] == 'cancelled' and current['expired_at'] == deadline
    assert client.post('/orders', json={'items': [{'sku': 'A', 'quantity': 2}, {'sku': 'B', 'quantity': 1}]}, headers={'Idempotency-Key': 'one'}).json() == current
    with database() as db:
        assert [(p.stock, p.reserved_stock) for p in db.scalars(select(Product))] == [(10, 0), (10, 0)]
        assert len(list(db.scalars(select(Movement).where(Movement.kind == 'cancel')))) == 2


def test_bounded_batch_and_legacy(client, database):
    setup_products(client)
    orders = [reserve(client, str(i)) for i in range(3)]
    with database() as db, db.begin():
        db.execute(update(Order).where(Order.id == orders[0]['id']).values(expires_at=None))
    deadline = max(o['expires_at'] for o in orders)
    assert expire_due(database, limit=1, now=deadline) == 1
    assert expire_due(database, limit=1, now=deadline) == 1
    assert expire_due(database, now=deadline) == 0
    assert client.get('/orders/' + orders[0]['id']).json()['status'] == 'reserved'
    with pytest.raises(ValueError):
        expire_due(database, limit=101)


def test_workers_and_manual_cancel_race(client, database):
    setup_products(client)
    order = reserve(client, 'race')
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [pool.submit(expire_due, database, now=order['expires_at']) for _ in range(2)]
        cancel = pool.submit(client.post, '/orders/' + order['id'] + '/cancel')
        assert sum(job.result() for job in jobs) in (0, 1)
        assert cancel.result().status_code == 200
    with database() as db:
        assert [(p.stock, p.reserved_stock) for p in db.scalars(select(Product))] == [(10, 0), (10, 0)]
        assert len(list(db.scalars(select(Movement).where(Movement.kind == 'cancel')))) == 2


def test_failed_expiry_does_not_block_other_orders(client, database, monkeypatch):
    from stockroom import worker

    setup_products(client)
    orders = [reserve(client, str(i)) for i in range(2)]
    bad = orders[0]['id']
    real_expire = worker.expire

    def fail_one(db, order_id, now):
        if order_id == bad:
            raise RuntimeError('injected failure')
        return real_expire(db, order_id, now)

    monkeypatch.setattr(worker, 'expire', fail_one)
    with pytest.raises(worker.ExpiryBatchError) as error:
        expire_due(database, now=max(o['expires_at'] for o in orders))
    assert (error.value.completed, error.value.failed) == (1, 1)
    assert client.get('/orders/' + bad).json()['status'] == 'reserved'
    assert client.get('/orders/' + orders[1]['id']).json()['status'] == 'cancelled'
