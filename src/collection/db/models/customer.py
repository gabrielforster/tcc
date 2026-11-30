"""A tenant's debtors and what they owe."""

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Date,
    DateTime,
    ForeignKeyConstraint,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import Mapped, mapped_column

from collection.db.base import Base, TenantScoped


class ReceivableStatus(enum.StrEnum):
    OPEN = "open"
    PAID = "paid"
    PAID_LATE = "paid_late"
    DEFAULTED = "defaulted"
    AGREEMENT = "agreement"


def days_overdue(due_date: date, as_of: date) -> int:
    """Whole days past due on `as_of`; a receivable not yet due is zero, never negative."""
    return max(0, (as_of - due_date).days)


class Customer(TenantScoped, Base):
    __tablename__ = "customers"
    __table_args__ = (
        UniqueConstraint("tenant_id", "external_id"),
        # The target of `Receivable`'s composite foreign key.
        UniqueConstraint("tenant_id", "id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    external_id: Mapped[str] = mapped_column(String(100))
    pseudonym: Mapped[str] = mapped_column(String(64))
    preferred_channel: Mapped[str | None] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Receivable(TenantScoped, Base):
    __tablename__ = "receivables"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "customer_id"], ["customers.tenant_id", "customers.id"]),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    customer_id: Mapped[uuid.UUID] = mapped_column(index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    due_date: Mapped[date] = mapped_column(Date)
    days_overdue: Mapped[int]
    status: Mapped[ReceivableStatus] = mapped_column(
        SAEnum(
            ReceivableStatus,
            name="receivable_status",
            values_callable=lambda e: [m.value for m in e],
        ),
        default=ReceivableStatus.OPEN,
    )
