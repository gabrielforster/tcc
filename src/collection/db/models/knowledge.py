"""Knowledge as immutable versions, so "what did the agent see?" stays answerable."""

import enum
import uuid
from datetime import datetime

from pgvector.sqlalchemy import Vector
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

from collection.config import settings
from collection.db.base import Base, TenantScoped


class Audience(enum.StrEnum):
    CUSTOMER = "customer"
    INTERNAL = "internal"


class KnowledgeDocument(TenantScoped, Base):
    __tablename__ = "knowledge_documents"
    __table_args__ = (
        UniqueConstraint("tenant_id", "path"),
        # The target of `KnowledgeVersion`'s composite foreign key.
        UniqueConstraint("tenant_id", "id"),
        # use_alter: the tables reference each other; NULL until the first version.
        ForeignKeyConstraint(
            ["tenant_id", "current_version_id"],
            ["knowledge_versions.tenant_id", "knowledge_versions.id"],
            name="fk_knowledge_documents_current_version",
            use_alter=True,
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(String(300))
    path: Mapped[str] = mapped_column(String(500))
    audience: Mapped[Audience] = mapped_column(
        SAEnum(Audience, name="knowledge_audience", values_callable=lambda e: [m.value for m in e]),
        default=Audience.CUSTOMER,
    )
    current_version_id: Mapped[uuid.UUID | None]


class KnowledgeVersion(TenantScoped, Base):
    __tablename__ = "knowledge_versions"
    __table_args__ = (
        UniqueConstraint("document_id", "number"),
        # The target of `KnowledgeChunk`'s composite foreign key, and of the document's
        # pointer to its current version.
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["knowledge_documents.tenant_id", "knowledge_documents.id"],
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(index=True)
    number: Mapped[int]
    content_hash: Mapped[str] = mapped_column(String(64))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class KnowledgeChunk(TenantScoped, Base):
    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        UniqueConstraint("version_id", "ordinal"),
        # The target of `TurnRetrieval`'s foreign key, which cites a chunk together with
        # the version it was read from.
        UniqueConstraint("tenant_id", "version_id", "id"),
        ForeignKeyConstraint(
            ["tenant_id", "version_id"],
            ["knowledge_versions.tenant_id", "knowledge_versions.id"],
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    version_id: Mapped[uuid.UUID] = mapped_column(index=True)
    ordinal: Mapped[int]
    text: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list[float]] = mapped_column(Vector(settings.embedding_dimensions))
    word_count: Mapped[int]
