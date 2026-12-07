import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from stockroom.database import Base, connect
from stockroom.migration import require_current_schema, upgrade
from stockroom.models import Order, User
from stockroom.service import cancel


def test_migration_preserves_historical_stock_and_orders(database_url):
    engine, sessions = connect(database_url)
    try:
        with pytest.raises(RuntimeError, match="migrate first"):
            require_current_schema(engine)
        upgrade(engine, "0001_inventory")
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO products (sku,name,stock) VALUES ('A','Cable',7)"))
            conn.execute(text("INSERT INTO orders (id,idempotency_key,sku,quantity,status) VALUES ('old','old-key','A',3,'reserved')"))
        upgrade(engine)
        upgrade(engine)  # safe repeat
        require_current_schema(engine)
        with sessions() as db:
            order = db.get(Order, "old")
            assert order.quantity == 3 and order.status == "reserved"
            assert order.expires_at is None and order.expired_at is None
            owner = db.get(User, order.owner_id)
            assert owner.active is False
            assert db.scalar(text("SELECT stock FROM products WHERE sku='A'")) == 7
            assert db.scalar(text("SELECT reserved_stock FROM products WHERE sku='A'")) == 3
            assert db.scalar(text("SELECT delta FROM inventory_movements WHERE sku='A'")) == 7
        with sessions() as db:
            assert cancel(db, "old", None).status == "cancelled"
        with sessions() as db:
            assert db.scalar(text("SELECT stock FROM products WHERE sku='A'")) == 10
            assert db.scalar(text("SELECT reserved_stock FROM products WHERE sku='A'")) == 0
            assert db.scalar(text("SELECT SUM(delta) FROM inventory_movements WHERE sku='A'")) == 10
        with engine.connect() as conn:
            assert compare_metadata(MigrationContext.configure(conn), Base.metadata) == []
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(text("UPDATE products SET stock=-1 WHERE sku='A'"))
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(text("UPDATE orders SET owner_id='missing' WHERE id='old'"))
    finally:
        engine.dispose()


def test_current_schema_skips_redundant_upgrade(database_url, monkeypatch):
    engine, _ = connect(database_url)
    try:
        upgrade(engine)
        def unexpected_upgrade(*args, **kwargs):
            pytest.fail("Alembic upgrade must not run for an already-current schema")
        monkeypatch.setattr("stockroom.migration.command.upgrade", unexpected_upgrade)
        upgrade(engine)
        require_current_schema(engine)
    finally:
        engine.dispose()


def test_workspace_supports_head_without_authentication(anonymous):
    response = anonymous.get("/")
    head = anonymous.head("/")
    assert response.status_code == head.status_code == 200
    assert head.content == b""
    assert head.headers["content-type"] == response.headers["content-type"]
    assert head.headers["content-security-policy"] == response.headers["content-security-policy"]
    assert head.headers["content-length"] == str(len(response.content))
