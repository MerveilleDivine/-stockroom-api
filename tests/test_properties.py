"""Bounded, reproducible model-based checks against the HTTP API and database."""
from random import Random
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from stockroom import auth, service
from stockroom.models import AccessSession, AuthAttempt, Movement, Order, OrderItem, Product, User
from stockroom.schemas import MultiOrderCreate, OrderView
from stockroom.worker import expire_due


def test_canonical_replay_and_response_independent_of_database_collation():
    # Simulate a database returning a different ordering from Python's SKU order.
    order = Order(id='example', status='reserved', items=[
        OrderItem(sku='a', quantity=1), OrderItem(sku='Z', quantity=2)])
    assert service.replay(order, [('Z', 2), ('a', 1)]) == (order, False)
    assert [item.sku for item in OrderView.model_validate(order).items] == ['Z', 'a']


def test_release_uses_same_lock_order_as_reserve():
    # Observe the actual ordered UPDATEs without relying on a database collation.
    order = Order(id='example', status='cancelled', items=[
        OrderItem(sku='a', quantity=1), OrderItem(sku='Z', quantity=2)])
    seen = []
    db = SimpleNamespace(execute=lambda stmt: seen.append(stmt.compile().params['sku_1']), add=lambda _: None)
    service.release(db, order)
    assert seen == ['Z', 'a']


def test_cleanup_is_bounded_and_preserves_live_records(database):
    now = 10000
    with database() as db, db.begin():
        owner = db.scalar(select(User.id))
        db.add_all(AccessSession(token_hash=str(i), user_id=owner, expires_at=now - i) for i in range(5))
        db.add(AccessSession(token_hash='live', user_id=owner, expires_at=now + 1))
        db.add_all(AuthAttempt(scope=f'old-{i}', window_start=now - 100 - i, attempts=1) for i in range(5))
        db.add(AuthAttempt(scope='live', window_start=now, attempts=1))
    for expected in [2, 2, 1, 0]:
        with database() as db:
            assert auth.cleanup(db, now, limit=2) == (expected, expected)
    with database() as db:
        assert list(db.scalars(select(AccessSession.token_hash))) == ['live']
        assert list(db.scalars(select(AuthAttempt.scope))) == ['live']
        with pytest.raises(ValueError):
            auth.cleanup(db, now, limit=1001)


def snapshot(database):
    with database() as db:
        return (
            {p.sku: (p.stock, p.reserved_stock) for p in db.scalars(select(Product))},
            {o.id: (o.status, o.expired_at) for o in db.scalars(select(Order))},
            [(m.sku, m.order_id, m.kind, m.delta) for m in db.scalars(select(Movement).order_by(Movement.id))],
        )


@pytest.mark.parametrize('operation', ['reserve', 'cancel', 'expire', 'restock'])
def test_fault_after_flush_rolls_back_every_write(client, database, operation):
    for sku in ('A', 'B'):
        assert client.post('/products', json={'sku': sku, 'name': sku, 'stock': 10}).status_code == 201
    payload = MultiOrderCreate(items=[{'sku': 'A', 'quantity': 2}, {'sku': 'B', 'quantity': 3}])
    with database() as db:
        owner = db.scalar(select(User.id))
    with database() as db:
        existing, _ = service.reserve(db, payload, 'existing', owner)
    before = snapshot(database)
    with database() as db:
        def fail_after_flush(session):
            session.flush()
            raise RuntimeError('injected failure before commit')
        event.listen(db, 'before_commit', fail_after_flush)
        with pytest.raises(RuntimeError, match='injected failure'):
            if operation == 'reserve':
                service.reserve(db, payload, 'new', owner)
            elif operation == 'cancel':
                service.cancel(db, existing.id, owner)
            elif operation == 'expire':
                service.expire(db, existing.id, existing.expires_at)
            else:
                service.restock(db, 'A', 1, 'restock')
    assert snapshot(database) == before
    # A subsequent successful attempt must not be poisoned by partial work.
    with database() as db:
        if operation == 'reserve':
            assert service.reserve(db, payload, 'new', owner)[1]
        elif operation == 'cancel':
            assert service.cancel(db, existing.id, owner).status == 'cancelled'
        elif operation == 'expire':
            assert service.expire(db, existing.id, existing.expires_at)
        else:
            assert service.restock(db, 'A', 1, 'restock')[1]


@pytest.mark.parametrize('seed', [7, 42, 101])
def test_generated_order_sequences_preserve_inventory(client, database, monkeypatch, seed):
    rng = Random(seed)
    clock = 1000
    monkeypatch.setattr(service, 'time', lambda: clock)
    stock = {'A': 6, 'Z': 9, 'a': 12}
    total = stock.copy()
    orders = {}
    for sku, qty in stock.items():
        assert client.post('/products', json={'sku': sku, 'name': sku, 'stock': qty}).status_code == 201

    def reserve(key, items):
        return client.post('/orders', json={'items': [{'sku': sku, 'quantity': qty} for sku, qty in items]},
                           headers={'Idempotency-Key': key})

    def restore(order, expired_at=None):
        if order['active']:
            for sku, qty in order['items']:
                stock[sku] += qty
            order['active'] = False
            order['expired_at'] = expired_at

    for step in range(48):
        action = rng.choice(['reserve', 'reserve', 'restock', 'cancel', 'retry', 'conflict', 'expire'])
        if not orders and action in {'cancel', 'retry', 'conflict'}:
            action = 'reserve'
        if action == 'reserve':
            items = [(sku, rng.randint(1, 8)) for sku in rng.sample(list(stock), rng.randint(1, 3))]
            key = f'order-{step}'
            expected = all(stock[sku] >= qty for sku, qty in items)
            result = reserve(key, items)
            assert result.status_code == (201 if expected else 409), (seed, step, result.text)
            if expected:
                data = result.json()
                orders[key] = {'id': data['id'], 'items': items, 'active': True,
                               'deadline': clock + 900, 'expired_at': None}
                assert data['expires_at'] == clock + 900
                for sku, qty in items:
                    stock[sku] -= qty
        elif action == 'restock':
            sku = rng.choice(list(stock))
            qty = rng.randint(1, 8)
            url = f'/products/{sku}/restock'
            headers = {'Idempotency-Key': f'restock-{step}'}
            assert client.post(url, json={'quantity': qty}, headers=headers).status_code == 201
            assert client.post(url, json={'quantity': qty}, headers=headers).status_code == 200
            stock[sku] += qty
            total[sku] += qty
        elif action == 'expire':
            clock += rng.randint(1, 1000)
            due = [o for o in orders.values() if o['active'] and o['deadline'] <= clock]
            assert expire_due(database, now=clock) == len(due)
            for order in due:
                restore(order, expired_at=clock)
        else:
            key = rng.choice(list(orders))
            order = orders[key]
            if action == 'cancel':
                assert client.post(f"/orders/{order['id']}/cancel").status_code == 200
                restore(order)
            elif action == 'retry':
                result = reserve(key, order['items'][::-1])
                assert result.status_code == 200 and result.json()['id'] == order['id']
                assert result.json()['status'] == ('reserved' if order['active'] else 'cancelled')
            else:
                items = order['items'].copy()
                sku, qty = items[0]
                items[0] = (sku, qty + 1)
                assert reserve(key, items).status_code == 409
        products, persisted_orders, ledger = snapshot(database)
        assert products == {sku: (qty, total[sku] - qty) for sku, qty in stock.items()}, (seed, step)
        assert persisted_orders == {
            o['id']: ('reserved' if o['active'] else 'cancelled', o['expired_at']) for o in orders.values()}
        assert {sku: sum(m[3] for m in ledger if m[0] == sku) for sku in stock} == stock
        # Exactly one reserve movement per line, and one release only when closed.
        for order in orders.values():
            actual = sorted((m[0], m[2], m[3]) for m in ledger if m[1] == order['id'])
            expected = [(sku, 'reserve', -qty) for sku, qty in order['items']]
            if not order['active']:
                expected += [(sku, 'cancel', qty) for sku, qty in order['items']]
            assert actual == sorted(expected), (seed, step)
