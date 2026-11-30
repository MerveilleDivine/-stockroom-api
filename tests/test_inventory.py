from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest


def product(client, stock=10, sku="SKU-1"):
    response = client.post("/products", json={"sku": sku, "name": "Cable", "stock": stock})
    assert response.status_code == 201, response.text


def order(client, key="request-1", quantity=3, sku="SKU-1"):
    return client.post("/orders", json={"sku": sku, "quantity": quantity},
                       headers={"Idempotency-Key": key})


def stock(client):
    return client.get("/products/SKU-1").json()["stock"]


def parallel(count, action):
    barrier = Barrier(count, timeout=10)
    def invoke(i):
        barrier.wait()
        return action(i)
    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(invoke, range(count)))


def test_reserve_and_read(client):
    product(client)
    response = order(client)
    assert response.status_code == 201
    assert stock(client) == 7
    assert client.get(f"/orders/{response.json()['id']}").json() == response.json()


def test_duplicate_product(client):
    product(client)
    response = client.post("/products", json={"sku": "SKU-1", "name": "Other", "stock": 1})
    assert response.status_code == 409
    assert stock(client) == 10


def test_retry_returns_same_order_even_when_empty(client):
    product(client, stock=3)
    first, second = order(client), order(client)
    assert (first.status_code, second.status_code) == (201, 200)
    assert first.json() == second.json()
    assert stock(client) == 0


def test_key_conflict(client):
    product(client)
    assert order(client).status_code == 201
    result = order(client, quantity=2)
    assert result.status_code == 409
    assert result.json() == {"error": "idempotency_conflict"}
    assert stock(client) == 7


def test_failed_reservation_rolls_back_key_and_inventory(client):
    product(client, stock=2)
    assert order(client).json() == {"error": "insufficient_stock"}
    assert stock(client) == 2
    assert order(client, quantity=2).status_code == 201
    assert stock(client) == 0


def test_missing_product(client):
    assert order(client).status_code == 404
    assert client.get("/products/absent").status_code == 404


@pytest.mark.parametrize("quantity", [0, -1, 1.5, True, "3", 1000001])
def test_invalid_quantity(client, quantity):
    product(client)
    assert order(client, quantity=quantity).status_code == 422
    assert stock(client) == 10


def test_missing_key(client):
    product(client)
    assert client.post("/orders", json={"sku": "SKU-1", "quantity": 1}).status_code == 422


def test_cancel_twice(client):
    product(client)
    order_id = order(client).json()["id"]
    url = f"/orders/{order_id}/cancel"
    assert client.post(url).json()["status"] == "cancelled"
    assert client.post(url).json()["status"] == "cancelled"
    assert stock(client) == 10
    assert order(client).json()["status"] == "cancelled"
    assert stock(client) == 10


def test_missing_order(client):
    assert client.get("/orders/missing").status_code == 404
    assert client.post("/orders/missing/cancel").status_code == 404


def test_concurrent_reservations_cannot_oversell(client):
    product(client, stock=5)
    responses = parallel(10, lambda i: order(client, key=f"request-{i}", quantity=1))
    assert sorted(r.status_code for r in responses) == [201] * 5 + [409] * 5
    assert stock(client) == 0


def test_concurrent_retries_reserve_once(client):
    product(client)
    responses = parallel(8, lambda _: order(client))
    assert sorted(r.status_code for r in responses) == [200] * 7 + [201]
    assert len({r.json()["id"] for r in responses}) == 1
    assert stock(client) == 7


def test_concurrent_cancellation_restores_once(client):
    product(client)
    order_id = order(client).json()["id"]
    responses = parallel(8, lambda _: client.post(f"/orders/{order_id}/cancel"))
    assert all(r.status_code == 200 and r.json()["status"] == "cancelled" for r in responses)
    assert stock(client) == 10


def test_concurrent_conflicting_keys(client):
    product(client)
    responses = parallel(2, lambda i: order(client, quantity=i + 1))
    assert sorted(r.status_code for r in responses) == [201, 409]
    winner = next(r.json() for r in responses if r.status_code == 201)
    assert stock(client) == 10 - winner["quantity"]


def test_invalid_product(client):
    for payload in [
        {"sku": "bad sku", "name": "Cable", "stock": 1},
        {"sku": "SKU-1", "name": " ", "stock": 1},
        {"sku": "SKU-1", "name": "Cable", "stock": -1},
        {"sku": "SKU-1", "name": "Cable", "stock": True},
    ]:
        assert client.post("/products", json=payload).status_code == 422
    assert client.get("/products/SKU-1").status_code == 404
