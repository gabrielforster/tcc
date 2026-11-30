"""Serving-path retrieval: one SQL statement filtered by tenant, current version and audience.

Audience is an allow-list (`== CUSTOMER`) so new audiences are withheld by default. The scan is
exact; an ANN index would post-filter and cut recall per tenant.
"""

from collection.db.models import Audience, KnowledgeChunk, KnowledgeDocument, KnowledgeVersion
from collection.db.repository import TenantScope
from collection.rag.chunking import Chunk
from collection.rag.embeddings import get_embedder
from collection.rag.index import MIN_RELEVANCE, TOP_K, Retrieved


class PgVectorRetriever:
    def __init__(self, scope: TenantScope) -> None:
        self.scope = scope

    def search(self, query: str, top_k: int = TOP_K) -> list[Retrieved]:
        vector = [float(x) for x in get_embedder().encode([query])[0]]
        distance = KnowledgeChunk.embedding.cosine_distance(vector).label("distance")
        statement = (
            self.scope.select(KnowledgeChunk)
            .add_columns(KnowledgeDocument.path, distance)
            .join(
                KnowledgeVersion,
                (KnowledgeVersion.id == KnowledgeChunk.version_id)
                & (KnowledgeVersion.tenant_id == KnowledgeChunk.tenant_id),
            )
            .join(
                KnowledgeDocument,
                (KnowledgeDocument.current_version_id == KnowledgeVersion.id)
                & (KnowledgeDocument.tenant_id == KnowledgeVersion.tenant_id),
            )
            .where(KnowledgeDocument.audience == Audience.CUSTOMER)
            .order_by(distance, KnowledgeChunk.id)
            .limit(top_k)
        )
        hits = []
        for chunk, path, dist in self.scope.session.execute(statement):
            score = 1.0 - float(dist)
            if score < MIN_RELEVANCE:
                continue
            hits.append(
                Retrieved(
                    chunk=Chunk(
                        text=chunk.text,
                        document_id=path,
                        ordinal=chunk.ordinal,
                        metadata={"parent_id": path},
                    ),
                    score=score,
                    chunk_id=chunk.id,
                    version_id=chunk.version_id,
                )
            )
        return hits

    def search_documents(self, query: str, top_k: int = TOP_K) -> list[str]:
        seen: list[str] = []
        for hit in self.search(query, top_k=top_k * 3):
            if hit.document_id not in seen:
                seen.append(hit.document_id)
            if len(seen) == top_k:
                break
        return seen
