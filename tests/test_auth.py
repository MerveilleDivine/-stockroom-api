import time

import pytest
from sqlalchemy import select, update

from stockroom.auth import token_hash
from stockroom.models import AccessSession, User

PASSWORD = "a-long-test-password"


def register(client, email="customer@example.com", **extra):
    return client.post("/auth/register", json={"email": email, "password": PASSWORD, **extra})


def login(client, email="customer@example.com", password=PASSWORD):
    return client.post("/auth/login", json={"email": email, "password": password})


def customer(client, email="customer@example.com"):
    assert register(client, email).status_code == 202
    response = login(client, email)
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def create_stock(client):
    assert client.post("/products", json={"sku": "A", "name": "Cable", "stock": 10}).status_code == 201


def reserve(client, headers, key="same-key"):
    return client.post("/orders", json={"sku": "A", "quantity": 2}, headers={**headers, "Idempotency-Key": key})


@pytest.mark.parametrize("method,path,kwargs", [
    ("GET", "/products/A", {}), ("POST", "/products", {"json": {"sku": "A", "name": "Cable", "stock": 1}}),
    ("POST", "/orders", {"json": {"sku": "A", "quantity": 1}, "headers": {"Idempotency-Key": "x"}}),
    ("GET", "/orders/missing", {}), ("POST", "/orders/missing/cancel", {}),
    ("GET", "/auth/me", {}), ("POST", "/auth/logout", {}),
])
def test_protected_routes(anonymous, method, path, kwargs):
    response = anonymous.request(method, path, **kwargs)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_registration_normalizes_email_and_hashes_password(anonymous, database):
    response = register(anonymous, "Customer@EXAMPLE.COM")
    assert response.status_code == 202
    assert response.json() == {'message': 'registration_processed'}
    with database() as db:
        user = db.scalar(select(User).where(User.email == 'customer@example.com'))
        assert user.role == 'customer'
        assert user.password_hash.startswith('$argon2id$')
        assert PASSWORD not in user.password_hash
    duplicate = register(anonymous)
    assert duplicate.status_code == response.status_code
    assert duplicate.json() == response.json()


@pytest.mark.parametrize("payload", [
    {"email": "bad", "password": PASSWORD}, {"email": "a@b.com", "password": "short"},
    {"email": "a@b.com", "password": "x" * 129}, {"email": "a@b.com", "password": PASSWORD, "role": "admin"},
])
def test_invalid_registration(anonymous, payload):
    assert anonymous.post("/auth/register", json=payload).status_code == 422


def test_login_errors_are_indistinguishable(anonymous):
    register(anonymous)
    wrong = login(anonymous, password="incorrect")
    unknown = login(anonymous, "unknown@example.com")
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json() == {"error": "invalid_credentials"}


def test_token_storage_and_logout(anonymous, database):
    assert register(anonymous).status_code == 202
    response = login(anonymous)
    assert response.headers["Cache-Control"] == "no-store"
    token = response.json()["access_token"]
    assert response.json()["expires_in"] == 3600
    headers = {"Authorization": f"Bearer {token}"}
    with database() as db:
        session = db.get(AccessSession, token_hash(token))
        assert session is not None
        assert session.token_hash != token
        assert db.get(AccessSession, token) is None
    assert anonymous.get("/auth/me", headers=headers).status_code == 200
    assert anonymous.post("/auth/logout", headers=headers).status_code == 204
    assert anonymous.get("/auth/me", headers=headers).status_code == 401
    with database() as db:
        assert db.get(AccessSession, token_hash(token)) is None


def test_expired_session(anonymous, database):
    headers = customer(anonymous)
    with database() as db, db.begin():
        db.execute(update(AccessSession).values(expires_at=int(time.time()) - 1))
    assert anonymous.get("/auth/me", headers=headers).status_code == 401


def test_disabled_account(anonymous, database):
    headers = customer(anonymous)
    with database() as db, db.begin():
        db.execute(update(User).where(User.email == "customer@example.com").values(active=False))
    assert anonymous.get("/auth/me", headers=headers).status_code == 401
    assert login(anonymous).status_code == 401


def test_customer_cannot_create_product(client):
    headers = customer(client)
    response = client.post("/products", json={"sku": "A", "name": "Cable", "stock": 10}, headers=headers)
    assert response.status_code == 403
    assert client.get("/products/A").status_code == 404


def test_order_ownership_and_scoped_idempotency(client):
    create_stock(client)
    alice, bob = customer(client, "alice@example.com"), customer(client, "bob@example.com")
    first, second = reserve(client, alice), reserve(client, bob)
    assert first.status_code == second.status_code == 201
    order_id = first.json()["id"]
    assert order_id != second.json()["id"]
    assert reserve(client, alice).json() == first.json()
    assert reserve(client, bob).json() == second.json()
    assert client.get(f"/orders/{order_id}", headers=bob).status_code == 404
    assert client.post(f"/orders/{order_id}/cancel", headers=bob).status_code == 404
    assert client.get("/products/A").json()["stock"] == 6
    assert client.get(f"/orders/{order_id}", headers=alice).status_code == 200
    assert client.get(f"/orders/{order_id}").status_code == 200
    assert client.post(f"/orders/{order_id}/cancel").status_code == 200
    assert client.get("/products/A").json()["stock"] == 8


def test_logout_does_not_revoke_other_session(anonymous):
    first = customer(anonymous)
    second_token = login(anonymous).json()["access_token"]
    second = {"Authorization": f"Bearer {second_token}"}
    assert anonymous.post("/auth/logout", headers=first).status_code == 204
    assert anonymous.get("/auth/me", headers=second).status_code == 200


@pytest.mark.parametrize("header", ["Bearer invalid", "Basic bad", "Bearer " + "x" * 129])
def test_bad_authorization(anonymous, header):
    assert anonymous.get("/auth/me", headers={"Authorization": header}).status_code == 401


def test_invalid_credentials_are_not_echoed_in_validation_errors(anonymous):
    password = "sensitive-" * 20
    for path in ("/auth/login", "/auth/register"):
        response = anonymous.post(path, json={"email": "customer@example.com", "password": password})
        assert response.status_code == 422
        assert password not in response.text
        assert all("input" not in error for error in response.json()["detail"])
