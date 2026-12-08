from __future__ import annotations

import re
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

# Strict RFC3339 date-time (requires seconds). Rejects date-only and HH:MM without :SS.
_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:\d{2})$"
)


def _require_rfc3339_datetime(value: object, *, field_name: str = "occurred_at") -> datetime:
    """RFC 3339 date-time with seconds and timezone — regex before fromisoformat."""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be an RFC 3339 date-time string")
    if not _RFC3339_RE.match(value):
        raise ValueError(
            f"{field_name} must be RFC 3339 date-time with seconds and timezone "
            f"(YYYY-MM-DDThh:mm:ss[.fff]Z|±hh:mm)"
        )
    normalized = value.replace("Z", "+00:00").replace("z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be a valid RFC 3339 date-time") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field_name} must include a timezone offset")
    return parsed


ProductStatus = Literal["CREATED", "ON_MODERATION", "MODERATED", "BLOCKED", "HARD_BLOCKED"]


class ErrorBody(BaseModel):
    code: str
    message: str


class CharacteristicIn(BaseModel):
    name: str
    value: str


class ImageIn(BaseModel):
    url: str
    ordering: int = 0


class ProductCreate(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    description: str = Field(min_length=1, max_length=5000)
    # Optional at schema level so a missing category_id becomes canon 400 in service, not FastAPI 422.
    category_id: UUID | None = None
    images: list[ImageIn] = Field(default_factory=list)
    characteristics: list[CharacteristicIn] = Field(default_factory=list)
    slug: str | None = None


class ProductUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, min_length=1, max_length=5000)


class CharacteristicOut(BaseModel):
    id: UUID
    name: str
    value: str


class ImageOut(BaseModel):
    id: UUID | None = None
    url: str
    ordering: int


class SKUCreate(BaseModel):
    product_id: UUID
    name: str = Field(min_length=1, max_length=255)
    price: int = Field(ge=0)
    discount: int = Field(default=0, ge=0)
    cost_price: int | None = None
    # OpenAPI: article is string|null with no maxLength — do not reject longer values.
    article: str | None = None
    stock_quantity: int = Field(default=0, ge=0)
    # OpenAPI: images default []; not required. Invalid image bodies stay 422.
    images: list[ImageIn] = Field(default_factory=list)
    characteristics: list[CharacteristicIn] = Field(default_factory=list)


class SKUOut(BaseModel):
    id: UUID
    product_id: UUID
    name: str
    price: int
    discount: int
    cost_price: int | None
    stock_quantity: int
    active_quantity: int
    reserved_quantity: int
    article: str | None
    deleted: bool
    images: list[ImageOut]
    characteristics: list[CharacteristicOut]
    created_at: datetime
    updated_at: datetime


class FieldReportIn(BaseModel):
    # Empty "" is valid (OpenAPI no minLength); missing / null / non-string → 400.
    field_name: str
    # OpenAPI FieldReport.comment is required string with no minLength — empty "" is valid; missing is not.
    comment: str
    sku_id: UUID | None = None
    reason_id: UUID | None = None

    @field_validator("field_name", mode="before")
    @classmethod
    def _field_name_must_be_str(cls, value):
        if value is None or not isinstance(value, str):
            raise ValueError("field_name must be a string")
        return value

    @field_validator("comment", mode="before")
    @classmethod
    def _comment_must_be_str(cls, value):
        if not isinstance(value, str):
            raise ValueError("comment must be a string")
        return value


class FieldReportOut(BaseModel):
    field_name: str
    # OpenAPI uses `comment`; keep `message` for backward-compatible assertions.
    comment: str
    message: str
    sku_id: UUID | None = None
    reason_id: UUID | None = None


class BlockingReasonOut(BaseModel):
    id: UUID
    title: str
    comment: str


class ProductOut(BaseModel):
    id: UUID
    seller_id: UUID
    category_id: UUID
    title: str
    slug: str
    description: str
    status: ProductStatus
    deleted: bool
    blocked: bool
    blocking_reason_id: UUID | None
    blocking_reason: BlockingReasonOut | None = None
    moderator_comment: str | None
    images: list[ImageOut]
    characteristics: list[CharacteristicOut]
    skus: list[SKUOut]
    field_reports: list[FieldReportOut] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class InventoryItem(BaseModel):
    sku_id: UUID
    quantity: int = Field(ge=1)


class ReserveRequest(BaseModel):
    idempotency_key: UUID
    order_id: UUID
    items: list[InventoryItem] = Field(min_length=1)


class UnreserveRequest(BaseModel):
    order_id: UUID
    items: list[InventoryItem] = Field(min_length=1)


class InventoryOrderResponse(BaseModel):
    order_id: UUID
    items: list[InventoryItem]


class ModerationEventRequest(BaseModel):
    idempotency_key: UUID
    product_id: UUID
    event_type: Literal["MODERATED", "BLOCKED"]
    occurred_at: datetime
    hard_block: bool = False
    blocking_reason_id: UUID | None = None
    moderator_comment: str | None = None
    moderator_id: UUID | None = None
    field_reports: list[FieldReportIn] | None = None
    # Optional B2B product.updated_at the moderator reviewed (from PRODUCT_* snapshot). CAS target.
    expected_updated_at: datetime | None = None

    @field_validator("occurred_at", mode="before")
    @classmethod
    def _occurred_at_rfc3339(cls, value):
        return _require_rfc3339_datetime(value)

    @field_validator("expected_updated_at", mode="before")
    @classmethod
    def _expected_updated_at_rfc3339(cls, value):
        if value is None or value == "":
            return None
        return _require_rfc3339_datetime(value, field_name="expected_updated_at")

    @field_validator("event_type", mode="before")
    @classmethod
    def _event_type_must_be_str(cls, value):
        if not isinstance(value, str):
            raise ValueError("event_type must be a string")
        return value

    @field_validator("hard_block", mode="before")
    @classmethod
    def _hard_block_must_be_bool(cls, value):
        # No silent coercion from 1/"true"/null — wrong types → 400 VALIDATION_ERROR.
        if isinstance(value, bool):
            return value
        raise ValueError("hard_block must be a boolean")

    @field_validator("moderator_comment", mode="before")
    @classmethod
    def _moderator_comment_str_or_none(cls, value):
        if value is None or isinstance(value, str):
            return value
        raise ValueError("moderator_comment must be a string or null")


class ProductPublicShortOut(BaseModel):
    id: UUID
    title: str
    slug: str
    status: ProductStatus
    category_id: UUID
    min_price: int
    cover_image: str | None = None
    created_at: datetime


class ProductPublicPage(BaseModel):
    items: list[ProductPublicShortOut]
    total_count: int
    limit: int
    offset: int


class SKUPublicOut(BaseModel):
    id: UUID
    product_id: UUID
    name: str
    price: int
    discount: int
    stock_quantity: int
    active_quantity: int
    article: str | None
    images: list[ImageOut]
    characteristics: list[CharacteristicOut]


class ProductServiceOut(BaseModel):
    id: UUID
    seller_id: UUID
    category_id: UUID
    title: str
    slug: str
    description: str
    status: ProductStatus
    images: list[ImageOut]
    characteristics: list[CharacteristicOut]
    skus: list[SKUPublicOut]
    created_at: datetime
    updated_at: datetime


class PublicProductsBatchRequest(BaseModel):
    product_ids: list[UUID] = Field(max_length=100)
