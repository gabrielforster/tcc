"""The models the platform trains, and what they say about a tenant's customers."""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime, Float, ForeignKey, ForeignKeyConstraint, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from collection.db.base import Base, TenantScoped


def _now() -> datetime:
    return datetime.now(UTC)


class PlatformModel(Base):
    __tablename__ = "platform_models"
    __table_args__ = (UniqueConstraint("kind", "version"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(String(64))
    version: Mapped[int]
    trained_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB)
    artifact_key: Mapped[str] = mapped_column(String(1024))


class CustomerScore(TenantScoped, Base):
    __tablename__ = "customer_scores"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "customer_id"], ["customers.tenant_id", "customers.id"]),
        UniqueConstraint("tenant_id", "customer_id", "platform_model_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    customer_id: Mapped[uuid.UUID] = mapped_column(index=True)
    platform_model_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("platform_models.id"), index=True
    )
    score: Mapped[float] = mapped_column(Float)
    scored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
