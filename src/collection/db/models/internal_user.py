"""A person on the tenant's own staff who will sign in to the operator console."""

import uuid

from sqlalchemy import String, UniqueConstraint, true
from sqlalchemy.orm import Mapped, mapped_column

from collection.db.base import Base, TenantScoped


class InternalUser(TenantScoped, Base):
    __tablename__ = "internal_users"
    __table_args__ = (UniqueConstraint("tenant_id", "email"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(320))
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(50))
    active: Mapped[bool] = mapped_column(default=True, server_default=true())
