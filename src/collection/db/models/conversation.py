"""A conversation, its turns, and the evidence behind each answer."""

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import Mapped, mapped_column

from collection.db.base import Base, TenantScoped
from collection.domain.intent import Intent


class ConversationState(enum.StrEnum):
    OPEN = "open"
    ESCALATED = "escalated"
    CLOSED = "closed"


class Conversation(TenantScoped, Base):
    __tablename__ = "conversations"
    __table_args__ = (
        # The target of `Turn`'s composite foreign key.
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(["tenant_id", "customer_id"], ["customers.tenant_id", "customers.id"]),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    customer_id: Mapped[uuid.UUID] = mapped_column(index=True)
    channel: Mapped[str] = mapped_column(String(20))
    state: Mapped[ConversationState] = mapped_column(
        SAEnum(
            ConversationState,
            name="conversation_state",
            values_callable=lambda e: [m.value for m in e],
        ),
        default=ConversationState.OPEN,
    )
    #: `agent`, `queue`, or an operator email; an email's `@` keeps the three apart.
    holder: Mapped[str] = mapped_column(String(100), default="agent")
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    escalation_reason: Mapped[str | None] = mapped_column(Text)
    #: Set on erasure, so a purged thread differs from one never spoken in.
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Turn(TenantScoped, Base):
    __tablename__ = "turns"
    __table_args__ = (
        # The target of `TurnRetrieval`'s composite foreign key.
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(
            ["tenant_id", "conversation_id"], ["conversations.tenant_id", "conversations.id"]
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(index=True)
    role: Mapped[str] = mapped_column(String(20))
    text: Mapped[str] = mapped_column(Text)
    intent: Mapped[Intent | None] = mapped_column(
        SAEnum(Intent, name="turn_intent", values_callable=lambda e: [m.value for m in e])
    )
    confidence: Mapped[float | None]
    responder: Mapped[str | None] = mapped_column(String(50))
    provider: Mapped[str | None] = mapped_column(String(50))
    model: Mapped[str | None] = mapped_column(String(100))
    latency_ms: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )


class TurnRetrieval(TenantScoped, Base):
    __tablename__ = "turn_retrievals"
    __table_args__ = (
        UniqueConstraint("turn_id", "rank"),
        ForeignKeyConstraint(["tenant_id", "turn_id"], ["turns.tenant_id", "turns.id"]),
        ForeignKeyConstraint(
            ["tenant_id", "version_id", "chunk_id"],
            ["knowledge_chunks.tenant_id", "knowledge_chunks.version_id", "knowledge_chunks.id"],
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    turn_id: Mapped[uuid.UUID] = mapped_column(index=True)
    #: Copied from retrieval, never re-resolved: the current version may have moved on.
    version_id: Mapped[uuid.UUID] = mapped_column(index=True)
    chunk_id: Mapped[uuid.UUID]
    score: Mapped[float]
    rank: Mapped[int]
