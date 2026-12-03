import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from stockroom.api import create_app
from stockroom.auth import create_user
from stockroom.database import connect
from stockroom.migration import upgrade


@pytest.fixture
def database_url(tmp_path):
    pg_url = os.getenv("TEST_POSTGRES_URL")
    if not pg_url:
        yield f"sqlite:///{tmp_path / 'test.db'}"
        return
    engine = create_engine(pg_url)
    schema = f"test_{uuid4().hex}"
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    try:
        yield engine.url.update_query_dict({"options": f"-csearch_path={schema}"})
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        engine.dispose()


@pytest.fixture
def database(database_url):
    engine, sessions = connect(database_url)
    try:
        upgrade(engine)
        with sessions() as db:
            create_user(db, "admin@example.com", "test-password-long", "admin")
        yield sessions
    finally:
        engine.dispose()


@pytest.fixture
def anonymous(database_url, database):
    with TestClient(create_app(database_url, registration_enabled=True)) as test_client:
        yield test_client


@pytest.fixture
def client(anonymous):
    response = anonymous.post("/auth/login", json={"email": "admin@example.com", "password": "test-password-long"})
    assert response.status_code == 200, response.text
    anonymous.headers["Authorization"] = f"Bearer {response.json()['access_token']}"
    return anonymous
