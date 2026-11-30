"""Close open threads abandoned by a process that died before its session expired."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from collection.db.models.conversation import Conversation, ConversationState, Turn
from collection.db.repository import TenantScope

# Far wider than the session TTL: only the last turn is visible, so a live but silent
# thread must never fall inside the window.
ABANDONED_AFTER_SECONDS = 24 * 60 * 60


def find_abandoned(
    scope: TenantScope,
    *,
    after_seconds: int = ABANDONED_AFTER_SECONDS,
    now: datetime | None = None,
) -> list[Conversation]:
    cutoff = (now or datetime.now(UTC)) - timedelta(seconds=after_seconds)
    last_turn = (
        select(Turn.conversation_id, func.max(Turn.created_at).label("last_at"))
        .where(Turn.tenant_id == scope.tenant_id)
        .group_by(Turn.conversation_id)
        .subquery()
    )
    statement = (
        scope.select(Conversation)
        .outerjoin(last_turn, last_turn.c.conversation_id == Conversation.id)
        .where(
            Conversation.state == ConversationState.OPEN,
            func.coalesce(last_turn.c.last_at, Conversation.opened_at) < cutoff,
        )
        .order_by(Conversation.opened_at)
    )
    return list(scope.session.scalars(statement).all())


def close_abandoned(
    scope: TenantScope,
    *,
    after_seconds: int = ABANDONED_AFTER_SECONDS,
    now: datetime | None = None,
) -> list[Conversation]:
    closed_at = now or datetime.now(UTC)
    abandoned = find_abandoned(scope, after_seconds=after_seconds, now=closed_at)
    for conversation in abandoned:
        conversation.state = ConversationState.CLOSED
        conversation.closed_at = closed_at
    scope.session.flush()
    return abandoned
