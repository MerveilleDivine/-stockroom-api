from uuid import uuid4
from typing import cast

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import Order, Product
from .schemas import OrderCreate, ProductCreate


class DomainError(Exception):
    def __init__(self, status: int, code: str, retry_after: int | None = None):
        self.status = status
        self.code = code
        self.retry_after = retry_after
        super().__init__(code)


def create_product(db: Session, data: ProductCreate) -> Product:
    product = Product(**data.model_dump())
    try:
        with db.begin():
            db.add(product)
    except IntegrityError:
        if db.get(Product, data.sku) is not None:
            raise DomainError(409, "sku_exists") from None
        raise
    return product


def get_product(db: Session, sku: str) -> Product:
    product = db.get(Product, sku)
    if product is None:
        raise DomainError(404, "product_not_found")
    return product


def get_order(db: Session, order_id: str, owner_id: str | None) -> Order:
    order = db.scalar(select(Order).where(*order_scope(order_id, owner_id)))
    if order is None:
        raise DomainError(404, "order_not_found")
    return order


def order_scope(order_id: str, owner_id: str | None):
    filters = [Order.id == order_id]
    if owner_id is not None:
        filters.append(Order.owner_id == owner_id)
    return filters


def replay(order: Order, data: OrderCreate) -> tuple[Order, bool]:
    if (order.sku, order.quantity) != (data.sku, data.quantity):
        raise DomainError(409, "idempotency_conflict")
    return order, False


def reserve(db: Session, data: OrderCreate, key: str, owner_id: str) -> tuple[Order, bool]:
    lookup = select(Order).where(Order.owner_id == owner_id, Order.idempotency_key == key)
    try:
        with db.begin():
            # Insert the unique request before changing inventory. A competing
            # retry cannot reserve stock twice; both writes commit or roll back.
            existing = db.scalar(lookup)
            if existing is not None:
                return replay(existing, data)
            get_product(db, data.sku)
            order = Order(id=str(uuid4()), owner_id=owner_id, idempotency_key=key, sku=data.sku,
                          quantity=data.quantity, status="reserved")
            db.add(order)
            db.flush()
            result = db.execute(update(Product).where(
                Product.sku == data.sku, Product.stock >= data.quantity
            ).values(stock=Product.stock - data.quantity))
            if cast(CursorResult, result).rowcount != 1:
                raise DomainError(409, "insufficient_stock")
        return order, True
    except IntegrityError:
        # The failed transaction is already rolled back by the context manager.
        existing = db.scalar(lookup)
        if existing is not None:
            return replay(existing, data)
        raise


def cancel(db: Session, order_id: str, owner_id: str | None) -> Order:
    with db.begin():
        # Only the transaction that changes the status can restore inventory.
        changed = db.execute(update(Order).where(
            *order_scope(order_id, owner_id), Order.status == "reserved"
        ).values(status="cancelled").returning(Order.sku, Order.quantity)).one_or_none()
        if changed is not None:
            db.execute(update(Product).where(Product.sku == changed.sku).values(
                stock=Product.stock + changed.quantity))
        return get_order(db, order_id, owner_id)
