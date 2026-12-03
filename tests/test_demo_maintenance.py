import asyncio

from fastapi.testclient import TestClient

from stockroom import maintenance
from stockroom.api import create_app
from stockroom.models import Order, Product
from test_inventory import order, product


def test_demo_startup_expires_overdue_orders(client, database, database_url):
    product(client, 10)
    result = order(client)
    assert result.status_code == 201
    order_id = result.json()["id"]
    with database() as db, db.begin():
        db.get(Order, order_id).expires_at = 1

    with TestClient(create_app(database_url, demo_maintenance=True)) as demo:
        assert demo.get("/health/ready").status_code == 200
        with database() as db:
            assert db.get(Order, order_id).status == "cancelled"
            assert db.get(Product, "SKU-1").stock == 10


def test_maintenance_stops_without_waiting_for_interval(database):
    async def run():
        stop = asyncio.Event()
        task = asyncio.create_task(maintenance.maintenance_loop(database, stop))
        await asyncio.sleep(0)
        stop.set()
        await asyncio.wait_for(task, timeout=1)

    asyncio.run(run())


def test_cleanup_still_runs_when_expiry_fails(database, monkeypatch):
    def fail(_):
        raise RuntimeError("injected")

    called = []
    monkeypatch.setattr(maintenance, "expire_due", fail)
    monkeypatch.setattr(maintenance.auth, "cleanup", lambda db: called.append(True) or (0, 0))
    maintenance.maintenance_pass(database, True)
    assert called == [True]
