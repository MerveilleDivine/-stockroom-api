from time import time

from sqlalchemy import BigInteger, Boolean, CheckConstraint, ForeignKey, Integer, String, UniqueConstraint, Index
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


class User(Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint("role IN ('admin', 'customer')", name="user_role_valid"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16))
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class AccessSession(Base):
    __tablename__ = "access_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    expires_at: Mapped[int] = mapped_column(BigInteger, index=True)


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("stock >= 0", name="stock_nonnegative"),
        CheckConstraint("reserved_stock >= 0 AND stock + reserved_stock <= 1000000", name="stock_capacity"),
    )

    sku: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    stock: Mapped[int] = mapped_column(Integer)
    reserved_stock: Mapped[int] = mapped_column(Integer, default=0)


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("status IN ('reserved', 'cancelled')", name="order_status_valid"),
        UniqueConstraint("owner_id", "idempotency_key", name="order_owner_key_unique"),
        Index("ix_orders_due", "status", "expires_at", "id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16))

    expires_at: Mapped[int | None] = mapped_column(BigInteger)
    expired_at: Mapped[int | None] = mapped_column(BigInteger)

    items: Mapped[list["OrderItem"]] = relationship(order_by="OrderItem.sku", lazy="selectin")

    @property
    def sku(self) -> str | None:
        return self.items[0].sku if len(self.items) == 1 else None

    @property
    def quantity(self) -> int | None:
        return self.items[0].quantity if len(self.items) == 1 else None


class OrderItem(Base):
    __tablename__ = "order_items"
    __table_args__ = (CheckConstraint("quantity > 0 AND quantity <= 1000000", name="item_quantity_valid"),)

    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"), primary_key=True)
    sku: Mapped[str] = mapped_column(ForeignKey("products.sku"), primary_key=True)
    quantity: Mapped[int] = mapped_column(Integer)


class Movement(Base):
    __tablename__ = "inventory_movements"
    __table_args__ = (
        CheckConstraint("(kind = 'opening' AND delta >= 0 AND order_id IS NULL AND request_key IS NULL) OR (kind = 'restock' AND delta > 0 AND order_id IS NULL AND request_key IS NOT NULL) OR (kind = 'cancel' AND delta > 0 AND order_id IS NOT NULL AND request_key IS NULL) OR (kind = 'reserve' AND delta < 0 AND order_id IS NOT NULL AND request_key IS NULL)", name="movement_valid"),
        UniqueConstraint("sku", "request_key", name="movement_request_unique"),
        Index("ix_movements_sku_id", "sku", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sku: Mapped[str] = mapped_column(ForeignKey("products.sku"))
    order_id: Mapped[str | None] = mapped_column(ForeignKey("orders.id"))
    kind: Mapped[str] = mapped_column(String(16))
    delta: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[int] = mapped_column(BigInteger, default=lambda: int(time()))
    request_key: Mapped[str | None] = mapped_column(String(128))


class AuthAttempt(Base):
    __tablename__ = 'auth_attempts'
    __table_args__ = (CheckConstraint('attempts > 0', name='auth_attempts_positive'),)

    scope: Mapped[str] = mapped_column(String(100), primary_key=True)
    window_start: Mapped[int] = mapped_column(BigInteger, primary_key=True, index=True)
    attempts: Mapped[int] = mapped_column(Integer)
