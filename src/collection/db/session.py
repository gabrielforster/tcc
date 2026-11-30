"""Where a tenant is bound to a session, and the one place a query can be refused."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cache

from sqlalchemy import BindParameter, ClauseElement, Engine, create_engine, event
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Mapper, ORMExecuteState, Session, sessionmaker, with_loader_criteria
from sqlalchemy.sql import visitors
from sqlalchemy.sql.expression import UpdateBase

from collection.config import settings
from collection.db.base import TenantScoped
from collection.telemetry import instrument_engine

TENANT_COLUMN = "tenant_id"

_UNRESOLVED = object()

_UNNAMED = object()


class UnscopedQuery(RuntimeError):
    """A read that would have crossed the tenant boundary because no tenant was bound."""


class CrossTenantWrite(RuntimeError):
    """A write of a row belonging to a tenant other than the one the session serves."""


@cache
def engine() -> Engine:
    # A long-lived worker outlives a Postgres restart.
    created = create_engine(settings.database_url, pool_pre_ping=True)
    instrument_engine(created)
    return created


@cache
def session_factory() -> sessionmaker[Session]:
    # A post-commit refresh would run outside the guarded unit of work.
    return sessionmaker(bind=engine(), expire_on_commit=False)


@contextmanager
def unit_of_work(
    tenant_id: uuid.UUID | None = None, *, platform: bool = False
) -> Iterator[Session]:
    """A session bound to one tenant for its whole life, committed or rolled back as one."""
    session = session_factory()()
    bind_tenant(session, tenant_id, platform=platform)
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def bind_tenant(session: Session, tenant_id: uuid.UUID | None, *, platform: bool = False) -> None:
    """Bind the tenant a session serves. Rebinding it to another tenant is refused."""
    if platform and tenant_id is not None:
        raise CrossTenantWrite(
            "a session is a platform session or a tenant's, never both: the platform scope "
            f"reads across tenants, which would make the scope on {tenant_id} a label only"
        )
    bound = session.info.get(TENANT_COLUMN)
    if tenant_id is not None and bound is not None and bound != tenant_id:
        raise CrossTenantWrite(
            f"this session already serves tenant {bound}; it cannot also serve {tenant_id}"
        )
    if tenant_id is not None and session.info.get("platform"):
        raise CrossTenantWrite(
            "this is a platform session, which reads across tenants; a scope laid over it "
            f"would look like tenant {tenant_id} and not be one"
        )
    if platform and bound is not None:
        raise CrossTenantWrite(
            f"this session serves tenant {bound}; it cannot be raised to the platform scope"
        )
    if tenant_id is not None:
        session.info[TENANT_COLUMN] = tenant_id
    if platform:
        session.info["platform"] = True


def is_tenant_scoped(mapper: Mapper) -> bool:
    table = mapper.local_table
    return table is not None and TENANT_COLUMN in table.c


def _column_key(column: object) -> object:
    """The name an INSERT or UPDATE wrote under, whatever shape it was named by."""
    key = column if isinstance(column, str) else getattr(column, "key", None)
    return key if isinstance(key, str) else _UNNAMED


def _literal(value: object) -> object:
    """A written value if it can be resolved, `_UNRESOLVED` if it is an expression."""
    if isinstance(value, BindParameter):
        return value.value
    if isinstance(value, ClauseElement):
        return _UNRESOLVED
    return value


def _written_rows(state: ORMExecuteState) -> list[dict[object, object]]:
    """Every column/value map an ORM INSERT or UPDATE will send, however it was spelled."""
    rows: list[dict[object, object]] = []
    values = getattr(state.statement, "_values", None)
    if values:
        rows.append({_column_key(k): _literal(v) for k, v in values.items()})
    for group in getattr(state.statement, "_multi_values", ()) or ():
        rows.extend({_column_key(k): _literal(v) for k, v in row.items()} for row in group)
    parameters = state.parameters
    if isinstance(parameters, dict):
        rows.append({_column_key(k): v for k, v in parameters.items()})
    elif isinstance(parameters, list | tuple):
        rows.extend({_column_key(k): v for k, v in row.items()} for row in parameters)
    return rows


def _embedded_dml(statement: ClauseElement) -> Iterator[UpdateBase]:
    """An INSERT, UPDATE or DELETE carried *inside* another statement, usually in a CTE."""
    for root in (statement, *(getattr(statement, "_independent_ctes", ()) or ())):
        for element in visitors.iterate(root):
            if element is not statement and isinstance(element, UpdateBase):
                yield element


def _refuse_a_write_that_leaves_the_tenant(state: ORMExecuteState, bound: uuid.UUID) -> None:
    """An INSERT must name this tenant; an UPDATE must not rename one."""
    conflict = getattr(state.statement, "_post_values_clause", None)
    if conflict is not None and type(conflict).__name__ != "OnConflictDoNothing":
        raise CrossTenantWrite(
            f"an upsert can rewrite a row this session never saw, and it serves {bound}; "
            "read the row through TenantScope and write it back"
        )
    rows = _written_rows(state)
    if state.is_insert and not rows:
        raise CrossTenantWrite(
            f"this INSERT takes its rows from a query rather than from values, so the "
            f"{TENANT_COLUMN} it writes cannot be proved to be {bound}"
        )
    for row in rows:
        if _UNNAMED in row:
            raise CrossTenantWrite(
                f"this statement writes a column that cannot be named, so the "
                f"{TENANT_COLUMN} it writes cannot be proved to be {bound}"
            )
        if TENANT_COLUMN not in row:
            if state.is_insert:
                raise CrossTenantWrite(
                    f"this INSERT names no {TENANT_COLUMN}, and this session serves {bound}"
                )
            continue
        written = row[TENANT_COLUMN]
        if written != bound:
            raise CrossTenantWrite(
                f"this statement writes {TENANT_COLUMN}={written!r}, "
                f"and this session serves {bound}"
            )


@event.listens_for(Session, "do_orm_execute")
def _scope_the_statement_to_its_tenant(state: ORMExecuteState) -> None:
    """Every ORM statement passes here: selects, bulk writes, lazy loads and refreshes."""
    info = state.session.info
    if info.get("platform"):
        return
    bound = info.get(TENANT_COLUMN)
    # Checked even unbound: values written inside a read cannot be inspected.
    carried = next(
        (dml for dml in _embedded_dml(state.statement) if TENANT_COLUMN in dml.table.c), None
    )
    if carried is not None:
        raise CrossTenantWrite(
            f"this statement carries a write to {carried.table.name} inside it, and where "
            "it lands cannot be proved; write through TenantScope instead"
        )
    scoped = [mapper for mapper in state.all_mappers if is_tenant_scoped(mapper)]
    if bound is None:
        if scoped:
            raise UnscopedQuery(
                f"{scoped[0].class_.__name__} is tenant-scoped and this session binds no "
                "tenant; go through TenantScope, or ask for the platform scope explicitly"
            )
        return
    if scoped and (state.is_insert or state.is_update):
        _refuse_a_write_that_leaves_the_tenant(state, bound)
    # Refreshes and relationship loads inherit the parent's criteria.
    if state.is_column_load or state.is_relationship_load:
        return
    state.statement = state.statement.options(
        with_loader_criteria(TenantScoped, lambda cls: cls.tenant_id == bound, include_aliases=True)
    )


@event.listens_for(Session, "before_flush")
def _refuse_a_cross_tenant_write(
    session: Session, flush_context: object, instances: object
) -> None:
    """The write half: a staged row has to belong to the tenant the session serves."""
    if session.info.get("platform"):
        return
    bound = session.info.get(TENANT_COLUMN)
    for obj in (*session.new, *session.dirty, *session.deleted):
        mapper = sa_inspect(obj).mapper
        if not is_tenant_scoped(mapper):
            continue
        carried = getattr(obj, TENANT_COLUMN, None)
        if bound is None:
            raise CrossTenantWrite(
                f"{type(obj).__name__} is tenant-scoped and this session binds no tenant; "
                "stage it through TenantScope.add"
            )
        if carried != bound:
            raise CrossTenantWrite(
                f"{type(obj).__name__} belongs to tenant {carried}, and this session serves {bound}"
            )
