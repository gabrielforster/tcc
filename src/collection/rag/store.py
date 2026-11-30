"""Publishing knowledge: the one write path into the versioned tables.

Vectors are computed once per version and never recomputed. `audience` lives on the document
row and applies to every version immediately; `None` leaves it unchanged, so editing an
internal document never widens it to customers by accident.
"""

import hashlib
import unicodedata

from sqlalchemy import func

from collection.config import settings
from collection.db.models import Audience, KnowledgeChunk, KnowledgeDocument, KnowledgeVersion
from collection.db.repository import TenantScope
from collection.rag.chunking import chunk_text
from collection.rag.embeddings import get_embedder


def normalise(body: str) -> str:
    text = unicodedata.normalize("NFC", body).replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in text.split("\n")).strip("\n")


def content_hash(body: str) -> str:
    return hashlib.sha256(normalise(body).encode("utf-8")).hexdigest()


def _apply_metadata(document: KnowledgeDocument, title: str, audience: Audience | None) -> None:
    document.title = title
    if audience is not None:
        document.audience = audience


def publish_document(
    scope: TenantScope,
    *,
    title: str,
    path: str,
    body: str,
    audience: Audience | None = None,
) -> KnowledgeVersion:
    text = normalise(body)
    if not text:
        raise ValueError(f"{path} has an empty body; a version with no chunks retrieves nothing")
    digest = content_hash(text)
    session = scope.session

    # Row lock serialises version numbering across the slow embedding step. A first publish
    # has no row; UNIQUE (tenant_id, path) makes the loser raise IntegrityError and retry.
    document = list(
        session.scalars(
            scope.select(KnowledgeDocument).where(KnowledgeDocument.path == path).with_for_update()
        )
    )
    if document:
        current = document[0]
        if current.current_version_id is not None:
            version = scope.get(KnowledgeVersion, current.current_version_id)
            if version is not None and version.content_hash == digest:
                _apply_metadata(current, title, audience)
                session.flush()
                return version
        _apply_metadata(current, title, audience)
    else:
        current = KnowledgeDocument(title=title, path=path, audience=audience or Audience.CUSTOMER)
        scope.add(current)
        session.flush()

    latest = session.scalar(
        scope.select(KnowledgeVersion)
        .with_only_columns(func.max(KnowledgeVersion.number))
        .where(KnowledgeVersion.document_id == current.id)
    )
    version = KnowledgeVersion(
        document_id=current.id, number=(latest or 0) + 1, content_hash=digest, body=text
    )
    scope.add(version)
    session.flush()

    chunks = chunk_text(text, str(version.id))
    vectors = get_embedder().encode([chunk.text for chunk in chunks]) if chunks else []
    for chunk, vector in zip(chunks, vectors, strict=True):
        if len(vector) != settings.embedding_dimensions:
            raise ValueError(
                f"the embedder produced {len(vector)} dimensions; the platform stores "
                f"{settings.embedding_dimensions}"
            )
        scope.add(
            KnowledgeChunk(
                version_id=version.id,
                ordinal=chunk.ordinal,
                text=chunk.text,
                embedding=[float(x) for x in vector],
                word_count=chunk.word_count,
            )
        )
    current.current_version_id = version.id
    session.flush()
    return version
