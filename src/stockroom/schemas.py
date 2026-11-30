from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

SKU = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
Quantity = Annotated[int, Field(strict=True, gt=0, le=1_000_000)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProductCreate(Input):
    sku: SKU
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    stock: Annotated[int, Field(strict=True, ge=0, le=1_000_000)]


class ProductView(ProductCreate):
    model_config = ConfigDict(from_attributes=True)


class OrderCreate(Input):
    sku: SKU
    quantity: Quantity


class OrderItemView(OrderCreate):
    model_config = ConfigDict(from_attributes=True)


class MultiOrderCreate(Input):
    items: Annotated[list[OrderCreate], Field(min_length=1, max_length=50)]


class OrderView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    status: Literal["reserved", "cancelled"]
    items: list[OrderItemView]
    expires_at: int | None = None
    expired_at: int | None = None
    sku: SKU | None = None
    quantity: Quantity | None = None

    @field_validator("items")
    @classmethod
    def canonical_items(cls, items: list[OrderItemView]) -> list[OrderItemView]:
        return sorted(items, key=lambda item: item.sku)


class Restock(Input):
    quantity: Quantity


class MovementView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    sku: SKU
    order_id: str | None
    kind: Literal["opening", "reserve", "cancel", "restock"]
    delta: int
    created_at: int


class Credentials(Input):
    email: Annotated[str, StringConstraints(min_length=1, max_length=254)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=128)]


class UserView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    email: str
    role: Literal["admin", "customer"]


class TokenView(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
