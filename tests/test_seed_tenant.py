import pytest
from sqlalchemy.orm import Session, sessionmaker

from collection.config import settings
from collection.data.sources.synthetic import SyntheticSource
from collection.db import session as session_module
from collection.db.models import (
    Audience,
    Customer,
    KnowledgeDocument,
    KnowledgeVersion,
    Receivable,
    TenantState,
)
from collection.db.repository import TenantScope
from collection.db.seed import seed_development_tenant, slugify
from collection.rag.retriever import PgVectorRetriever

CUSTOMER_FACING = {
    "faq.md",
    "politica-de-cobranca.md",
    "tabela-de-parcelamento.csv",
}
INTERNAL = {"limites-de-alcada.md", "script-de-negociacao.md"}
CUSTOMERS, INVOICES = 20, 60


@pytest.fixture
def seeding(db, bucket, monkeypatch):
    factory = sessionmaker(
        bind=db.get_bind(),
        class_=Session,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    monkeypatch.setattr(session_module, "session_factory", lambda: factory)
    monkeypatch.setattr(settings, "synthetic_n_customers", CUSTOMERS)
    monkeypatch.setattr(settings, "synthetic_n_invoices", INVOICES)


def _seeded_customer_ids() -> set[str]:
    source = SyntheticSource(n_customers=CUSTOMERS, n_invoices=INVOICES)
    return {str(cid) for cid in source.extract().customers["customer_id"]}


def _assert_the_source_was_ingested(scope: TenantScope) -> None:
    external_ids = [c.external_id for c in scope.all(Customer)]
    assert _seeded_customer_ids() <= set(external_ids)
    assert len(external_ids) == len(set(external_ids))

    by_id = {c.id: c.external_id for c in scope.all(Customer)}
    receivables = scope.all(Receivable)
    assert len(receivables) == INVOICES
    assert {by_id[r.customer_id] for r in receivables} <= _seeded_customer_ids()


def _scope(db, tenant_id) -> TenantScope:
    return TenantScope(
        Session(bind=db.connection(), join_transaction_mode="create_savepoint"), tenant_id
    )


@pytest.mark.db
def test_seeding_produces_an_active_tenant_that_can_answer(seeding, db):
    tenant = seed_development_tenant()

    assert tenant.state is TenantState.ACTIVE
    assert tenant.servable is True
    scope = _scope(db, tenant.id)
    _assert_the_source_was_ingested(scope)
    hits = PgVectorRetriever(scope).search("em quantas vezes posso parcelar a minha divida?")
    assert hits, "a seeded tenant retrieves nothing, so it has nothing to answer from"
    assert {hit.chunk.document_id for hit in hits} <= CUSTOMER_FACING


@pytest.mark.db
def test_the_operator_documents_are_seeded_as_internal(seeding, db):
    tenant = seed_development_tenant()

    scope = _scope(db, tenant.id)
    audiences = {document.path: document.audience for document in scope.all(KnowledgeDocument)}

    assert all(audiences[path] is Audience.INTERNAL for path in INTERNAL)
    assert set(audiences) == CUSTOMER_FACING | INTERNAL
    assert all(audiences[path] is Audience.CUSTOMER for path in CUSTOMER_FACING)
    retriever = PgVectorRetriever(scope)
    for question in (
        "qual o desconto maximo que posso conceder?",
        "como comecar a conversa de cobranca por telefone?",
    ):
        retrieved = {hit.chunk.document_id for hit in retriever.search(question, 10)}
        assert not retrieved & INTERNAL, question


@pytest.mark.db
def test_seeding_twice_does_not_duplicate_documents_or_versions(seeding, db):
    first = seed_development_tenant()
    before = _scope(db, first.id)
    documents = {d.path: d.current_version_id for d in before.all(KnowledgeDocument)}
    versions = len(before.all(KnowledgeVersion))

    again = seed_development_tenant()

    assert again.id == first.id
    assert again.state is TenantState.ACTIVE
    after = _scope(db, first.id)
    assert {d.path: d.current_version_id for d in after.all(KnowledgeDocument)} == documents
    assert len(after.all(KnowledgeVersion)) == versions
    _assert_the_source_was_ingested(after)


def test_a_name_with_nothing_to_slug_is_refused_rather_than_slugged_to_nothing():
    with pytest.raises(ValueError, match="tenant slug"):
        slugify("###")
