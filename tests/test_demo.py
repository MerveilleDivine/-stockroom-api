from fastapi.testclient import TestClient
from sqlalchemy import select, func

from stockroom.api import create_app
from stockroom.models import Product


def start(client):
    response = client.post("/demo/api/session")
    assert response.status_code == 201, response.text
    return {"Authorization": "Bearer " + response.json()["access_token"]}


def stock(client, headers, sku="CBL-001"):
    return client.get("/demo/api/products/" + sku, headers=headers).json()["stock"]


def test_review_uses_real_api_and_isolates_every_workspace(database_url, database, monkeypatch):
    monkeypatch.setattr("stockroom.demo.MIN_START_INTERVAL", 0)
    with TestClient(create_app(database_url, registration_enabled=False, demo_enabled=True)) as client:
        assert client.get("/demo").status_code == 200
        assert client.get("/demo/api/products").status_code == 401
        first, second = start(client), start(client)
        assert first != second
        assert stock(client, first) == stock(client, second) == 48
        assert client.get("/auth/me", headers=first).status_code == 401
        assert client.post("/demo/api/auth/register", headers=first,
                           json={"email": "new@example.com", "password": "test-password-long"}).status_code == 404

        key = {**first, "Idempotency-Key": "reservation-review"}
        data = {"items": [{"sku": "CBL-001", "quantity": 3}]}
        order = client.post("/demo/api/orders", headers=key, json=data)
        assert order.status_code == 201, order.text
        replay = client.post("/demo/api/orders", headers=key, json=data)
        assert replay.status_code == 200
        assert replay.json()["id"] == order.json()["id"]
        assert stock(client, first) == 45
        assert stock(client, second) == 48
        path = "/demo/api/orders/" + order.json()["id"]
        assert client.get(path, headers=second).status_code == 404
        assert client.post(path + "/cancel", headers=first).status_code == 200
        assert stock(client, first) == 48
        product = {"sku": "CUSTOM", "name": "Sample product", "stock": 5}
        assert client.post("/demo/api/products", headers=first, json=product).status_code == 201
        assert client.get("/demo/api/products/CUSTOM", headers=second).status_code == 404
        assert client.post("/demo/api/auth/logout", headers=first).status_code == 204
        assert client.get("/demo/api/products", headers=first).status_code == 401
        assert stock(client, second) == 48
    with database() as db:
        assert db.scalar(select(func.count()).select_from(Product)) == 0


def test_review_disabled_by_default(database_url, database, monkeypatch):
    monkeypatch.delenv("STOCKROOM_REVIEW_DEMO", raising=False)
    with TestClient(create_app(database_url)) as client:
        assert client.get("/demo").status_code == 404
        assert client.post("/demo/api/session").status_code == 404


def test_review_capacity_and_request_budget(database_url, database, monkeypatch):
    monkeypatch.setattr("stockroom.demo.MAX_SANDBOXES", 1)
    monkeypatch.setattr("stockroom.demo.MAX_REQUESTS", 2)
    monkeypatch.setattr("stockroom.demo.MIN_START_INTERVAL", 0)
    with TestClient(create_app(database_url, demo_enabled=True)) as client:
        first = start(client)
        assert client.post("/demo/api/session").status_code == 429
        assert stock(client, first) == 48
        assert stock(client, first) == 48
        assert client.get("/demo/api/products", headers=first).status_code == 401
        assert stock(client, start(client)) == 48
