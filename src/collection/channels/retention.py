"""Transcript purge at the end of the retention window (LGPD arts. 15 and 16)."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select

from collection.db.models.conversation import Conversation, ConversationState, Turn, TurnRetrieval
from collection.db.repository import TenantScope


def find_expired(
    scope: TenantScope,
    *,
    older_than_days: int,
    now: datetime | None = None,
) -> list[Conversation]:
    cutoff = (now or datetime.now(UTC)) - timedelta(days=older_than_days)
    statement = (
        scope.select(Conversation)
        .where(
            Conversation.state == ConversationState.CLOSED,
            Conversation.closed_at.is_not(None),
            Conversation.closed_at < cutoff,
            Conversation.purged_at.is_(None),
            # Marking an empty thread purged would claim an erasure that never happened.
            scope.select(Turn).where(Turn.conversation_id == Conversation.id).exists(),
        )
        .order_by(Conversation.closed_at)
    )
    return list(scope.session.scalars(statement).all())


def purge_transcripts(
    scope: TenantScope,
    *,
    older_than_days: int,
    now: datetime | None = None,
) -> list[Conversation]:
    purged_at = now or datetime.now(UTC)
    expired = find_expired(scope, older_than_days=older_than_days, now=purged_at)
    if not expired:
        return []

    ids = [conversation.id for conversation in expired]
    turns = scope.select(Turn).where(Turn.conversation_id.in_(ids)).with_only_columns(Turn.id)
    scope.session.execute(
        delete(TurnRetrieval).where(
            TurnRetrieval.tenant_id == scope.tenant_id,
            TurnRetrieval.turn_id.in_(select(turns.subquery().c.id)),
        )
    )
    scope.session.execute(
        delete(Turn).where(Turn.tenant_id == scope.tenant_id, Turn.conversation_id.in_(ids))
    )
    for conversation in expired:
        conversation.purged_at = purged_at
    scope.session.flush()
    return expired
