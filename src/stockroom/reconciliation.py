"""Read-only inventory checks against a consistent SQL statement snapshot."""
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .models import Movement, Order, OrderItem, Product

MAX_DISCREPANCIES = 100


def discrepancies(db: Session) -> list[dict[str, int | str]]:
    active = (select(OrderItem.sku.label("sku"), func.sum(OrderItem.quantity).label("units"))
              .join(Order, Order.id == OrderItem.order_id)
              .where(Order.status == "reserved").group_by(OrderItem.sku).subquery())
    ledger = (select(Movement.sku.label("sku"), func.sum(Movement.delta).label("units"))
              .group_by(Movement.sku).subquery())
    expected_reserved = func.coalesce(active.c.units, 0)
    expected_stock = func.coalesce(ledger.c.units, 0)
    statement = (select(Product.sku, Product.stock, Product.reserved_stock,
                        expected_stock.label("ledger_stock"),
                        expected_reserved.label("active_reserved"))
                 .outerjoin(active, active.c.sku == Product.sku)
                 .outerjoin(ledger, ledger.c.sku == Product.sku)
                 .where(or_(Product.stock != expected_stock,
                            Product.reserved_stock != expected_reserved,
                            ledger.c.sku.is_(None)))
                 .order_by(Product.sku).limit(MAX_DISCREPANCIES))
    return [{"sku": row.sku, "stock": row.stock, "reserved_stock": row.reserved_stock,
             "ledger_stock": row.ledger_stock, "active_reserved": row.active_reserved}
            for row in db.execute(statement)]
