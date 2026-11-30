"""A tenant, and the lifecycle that decides whether it may be served at all."""

import enum
import secrets
import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, String, func
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import Mapped, mapped_column

from collection.db.base import Base


class TenantState(enum.StrEnum):
    PROVISIONED = "provisioned"
    INGESTING = "ingesting"
    READY = "ready"
    ACTIVE = "active"
    SUSPENDED = "suspended"


class InvalidTransition(ValueError):
    """A move that is not on the ladder; carries both ends so the message can say which."""

    def __init__(self, current: TenantState, attempted: TenantState) -> None:
        super().__init__(f"a {current.value} tenant cannot become {attempted.value}")
        self.current = current
        self.attempted = attempted


_ALLOWED: dict[TenantState, frozenset[TenantState]] = {
    TenantState.PROVISIONED: frozenset({TenantState.INGESTING, TenantState.SUSPENDED}),
    TenantState.INGESTING: frozenset({TenantState.READY, TenantState.SUSPENDED}),
    TenantState.READY: frozenset({TenantState.ACTIVE, TenantState.SUSPENDED}),
    TenantState.ACTIVE: frozenset({TenantState.SUSPENDED}),
    TenantState.SUSPENDED: frozenset({TenantState.READY}),
}


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    tenant_key: Mapped[str] = mapped_column(String(64), unique=True)
    state: Mapped[TenantState] = mapped_column(
        SAEnum(TenantState, name="tenant_state", values_callable=lambda e: [m.value for m in e]),
        default=TenantState.PROVISIONED,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def __init__(self, **kwargs: object) -> None:
        # Column defaults only fire on flush; an unsaved tenant needs its key and state.
        kwargs.setdefault("id", uuid.uuid4())
        kwargs.setdefault("state", TenantState.PROVISIONED)
        kwargs.setdefault("tenant_key", secrets.token_urlsafe(16))
        super().__init__(**kwargs)

    @property
    def servable(self) -> bool:
        return self.state is TenantState.ACTIVE


def advance(tenant: Tenant, to: TenantState) -> None:
    if to not in _ALLOWED[tenant.state]:
        raise InvalidTransition(tenant.state, to)
    tenant.state = to
    # Only the first activation counts; resuming from suspension is not onboarding.
    if to is TenantState.ACTIVE and tenant.activated_at is None:
        tenant.activated_at = datetime.now(UTC)
