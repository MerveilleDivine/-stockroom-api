from time import time
from uuid import uuid4
from typing import cast

from sqlalchemy import func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from .models import Movement, Order, OrderItem, Product, User
from .schemas import MultiOrderCreate, OrderCreate, ProductCreate


RESERVATION_SECONDS = 15 * 60
MAX_CUSTOMER_RESERVATIONS = 10
MAX_CUSTOMER_RESERVED_UNITS = 1000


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
            db.flush()
            db.add(Movement(sku=product.sku, kind="opening", delta=product.stock))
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
    order = db.scalars(select(Order).options(joinedload(Order.items)).where(
        *order_scope(order_id, owner_id))).unique().one_or_none()
    if order is None:
        raise DomainError(404, "order_not_found")
    return order


def order_scope(order_id: str, owner_id: str | None):
    filters = [Order.id == order_id]
    if owner_id is not None:
        filters.append(Order.owner_id == owner_id)
    return filters


def normalized_items(data: OrderCreate | MultiOrderCreate) -> list[tuple[str, int]]:
    items = data.items if isinstance(data, MultiOrderCreate) else [data]
    result = sorted((item.sku, item.quantity) for item in items)
    if len({sku for sku, _ in result}) != len(result):
        raise DomainError(422, "duplicate_sku")
    return result


def replay(order: Order, items: list[tuple[str, int]]) -> tuple[Order, bool]:
    if sorted((item.sku, item.quantity) for item in order.items) != items:
        raise DomainError(409, "idempotency_conflict")
    return order, False


def reserve(db: Session, data: OrderCreate | MultiOrderCreate, key: str, owner_id: str) -> tuple[Order, bool]:
    items = normalized_items(data)
    lookup = select(Order).options(joinedload(Order.items)).where(
        Order.owner_id == owner_id, Order.idempotency_key == key)
    try:
        with db.begin():
            existing = db.scalars(lookup).unique().one_or_none()
            if existing is not None:
                return replay(existing, items)
            # Serialize new reservations per customer before checking quotas.
            # The existing-key fast path above does not consume quota.
            role = db.scalar(update(User).where(User.id == owner_id, User.active.is_(True))
                             .values(active=User.active).returning(User.role))
            if role is None:
                raise DomainError(401, "invalid_session")
            existing = db.scalars(lookup).unique().one_or_none()
            if existing is not None:
                return replay(existing, items)
            if role == "customer":
                active = select(Order.id).where(Order.owner_id == owner_id, Order.status == "reserved")
                count = db.scalar(select(func.count()).select_from(active.subquery())) or 0
                units = db.scalar(select(func.coalesce(func.sum(OrderItem.quantity), 0))
                                  .where(OrderItem.order_id.in_(active))) or 0
                if count >= MAX_CUSTOMER_RESERVATIONS or units + sum(q for _, q in items) > MAX_CUSTOMER_RESERVED_UNITS:
                    raise DomainError(409, "reservation_quota_exceeded")
            # Flush the unique request before touching inventory. Every operation
            # locks products in SKU order, preventing cyclic product lock waits.
            order = Order(id=str(uuid4()), owner_id=owner_id, idempotency_key=key, status="reserved",
                          expires_at=int(time()) + RESERVATION_SECONDS)
            db.add(order)
            db.flush()
            for sku, quantity in items:
                result = db.execute(update(Product).where(
                    Product.sku == sku, Product.stock >= quantity
                ).values(stock=Product.stock - quantity, reserved_stock=Product.reserved_stock + quantity))
                if cast(CursorResult, result).rowcount != 1:
                    get_product(db, sku)
                    raise DomainError(409, "insufficient_stock")
            order.items = [OrderItem(sku=sku, quantity=quantity) for sku, quantity in items]
            db.add_all(Movement(sku=sku, order_id=order.id, kind="reserve", delta=-quantity)
                       for sku, quantity in items)
        return order, True
    except IntegrityError:
        existing = db.scalars(lookup).unique().one_or_none()
        if existing is not None:
            return replay(existing, items)
        raise


def release(db: Session, order: Order) -> None:
    """Restore all lines after winning the reserved-to-cancelled transition."""
    # Database collations may differ from Python ordering. Use the same
    # lock order as reserve() on every backend.
    for item in sorted(order.items, key=lambda line: line.sku):
        db.execute(update(Product).where(Product.sku == item.sku).values(
            stock=Product.stock + item.quantity, reserved_stock=Product.reserved_stock - item.quantity))
        db.add(Movement(sku=item.sku, order_id=order.id, kind="cancel", delta=item.quantity))


def cancel(db: Session, order_id: str, owner_id: str | None) -> Order:
    with db.begin():
        changed = db.execute(update(Order).where(
            *order_scope(order_id, owner_id), Order.status == "reserved"
        ).values(status="cancelled").returning(Order.id)).scalar_one_or_none()
        order = get_order(db, order_id, owner_id)
        if changed is not None:
            release(db, order)
        return order


def expire(db: Session, order_id: str, now: int) -> bool:
    with db.begin():
        changed = db.scalar(update(Order).where(
            Order.id == order_id, Order.status == "reserved", Order.expires_at <= now
        ).values(status="cancelled", expired_at=now).returning(Order.id))
        if changed is None:
            return False
        release(db, get_order(db, order_id, None))
        return True


def restock(db: Session, sku: str, quantity: int, key: str) -> tuple[Movement, bool]:
    with db.begin():
        # Serialize requests for a product before checking the idempotency key.
        # SQLite has no row locks; a no-op write obtains its writer lock instead.
        if db.get_bind().dialect.name == "sqlite":
            db.execute(update(Product).where(Product.sku == sku).values(stock=Product.stock))
        product = db.scalar(select(Product).where(Product.sku == sku).with_for_update(key_share=True))
        if product is None:
            raise DomainError(404, "product_not_found")
        previous = db.scalar(select(Movement).where(Movement.sku == sku, Movement.request_key == key))
        if previous is not None:
            if previous.delta != quantity:
                raise DomainError(409, "idempotency_conflict")
            return previous, False
        if product.stock + product.reserved_stock + quantity > 1_000_000:
            raise DomainError(409, "stock_capacity_exceeded")
        product.stock += quantity
        movement = Movement(sku=sku, kind="restock", delta=quantity, request_key=key)
        db.add(movement)
    return movement, True


def movements(db: Session, sku: str, after: int, limit: int) -> list[Movement]:
    page = list(db.scalars(select(Movement).where(Movement.sku == sku, Movement.id > after)
                           .order_by(Movement.id).limit(limit)))
    if not page:
        get_product(db, sku)  # Distinguish an empty page from an unknown product.
    return page


def products(db: Session, after: str, limit: int) -> list[Product]:
    return list(db.scalars(select(Product).where(Product.sku > after).order_by(Product.sku).limit(limit)))


def orders(db: Session, owner_id: str, after: str, limit: int) -> list[Order]:
    # Limit the parent query before loading its bounded item collections.
    return list(db.scalars(select(Order).where(Order.owner_id == owner_id, Order.id > after)
                           .order_by(Order.id).limit(limit)))
