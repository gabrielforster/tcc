"""One command that turns a fresh clone into a tenant that can answer."""

import re
import uuid
from pathlib import Path

from sqlalchemy import select

from collection.config import settings
from collection.data.ingest import ingest
from collection.data.sources.synthetic import SyntheticSource
from collection.db.models import Audience, Tenant, TenantState, advance
from collection.db.models.tenant import InvalidTransition
from collection.db.repository import TenantScope
from collection.db.session import unit_of_work
from collection.rag.documents import INTERNAL_DOCUMENTS, SUPPORTED, load_file
from collection.rag.store import publish_document

_LADDER = (
    TenantState.PROVISIONED,
    TenantState.INGESTING,
    TenantState.READY,
    TenantState.ACTIVE,
)


def slugify(name: str) -> str:
    """The tenant's slug, refusing a name that has nothing to make one from."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug:
        raise ValueError(f"{name!r} has no letters or digits to build a tenant slug from.")
    return slug


def _climb_to(tenant: Tenant, rung: TenantState) -> None:
    """Advance up the ladder to `rung`, one rung at a time, from wherever the tenant is."""
    if tenant.state not in _LADDER:
        raise InvalidTransition(tenant.state, rung)
    for next_rung in _LADDER[_LADDER.index(tenant.state) + 1 : _LADDER.index(rung) + 1]:
        advance(tenant, next_rung)


def _title(body: str, path: Path) -> str:
    """The document's own first heading, or its file name read as words."""
    for line in body.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return path.stem.replace("-", " ").capitalize()


def knowledge_documents(directory: Path | str | None = None) -> list[tuple[str, str, str]]:
    """Every file under `knowledge/` as `(path, title, body)`, in a stable order."""
    root = Path(directory or settings.dir_knowledge)
    documents = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in SUPPORTED:
            continue
        body = "\n\n".join(part.text for part in load_file(path, root))
        documents.append((str(path.relative_to(root)), _title(body, path), body))
    return documents


def seed_development_tenant(name: str = "Desenvolvimento") -> Tenant:
    """Create (or re-seed) the development tenant and leave it servable."""
    tenant_id = _provision(name)
    with unit_of_work(tenant_id) as session:
        scope = TenantScope(session, tenant_id)
        for path, title, body in knowledge_documents():
            audience = Audience.INTERNAL if path in INTERNAL_DOCUMENTS else Audience.CUSTOMER
            publish_document(scope, title=title, path=path, body=body, audience=audience)
        ingest(scope, SyntheticSource())
    return _activate(tenant_id)


def _provision(name: str) -> uuid.UUID:
    """The tenant row, created if this is the first run, and moved to `INGESTING`."""
    with unit_of_work(platform=True) as session:
        slug = slugify(name)
        tenant = session.scalars(select(Tenant).where(Tenant.slug == slug)).first()
        if tenant is None:
            tenant = Tenant(name=name, slug=slug)
            session.add(tenant)
        _climb_to(tenant, TenantState.INGESTING)
        return tenant.id


def _activate(tenant_id: uuid.UUID) -> Tenant:
    """The last two rungs, and the tenant the caller gets back."""
    with unit_of_work(platform=True) as session:
        tenant = session.scalars(select(Tenant).where(Tenant.id == tenant_id)).one()
        _climb_to(tenant, TenantState.ACTIVE)
        return tenant
