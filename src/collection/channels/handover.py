"""Escalated-thread ownership. `holder` is "agent", "queue", or an operator email."""

import uuid
from datetime import UTC, datetime

from collection.db.models.conversation import Conversation, ConversationState
from collection.db.models.internal_user import InternalUser
from collection.db.repository import TenantScope

AGENT = "agent"
QUEUE = "queue"


class HandoverError(RuntimeError):
    pass


class NotEscalated(HandoverError):
    pass


class AlreadyHeld(HandoverError):
    pass


class UnknownOperator(HandoverError):
    pass


def queued(scope: TenantScope) -> list[Conversation]:
    # Escalation time is not stored; opened_at is a close proxy.
    statement = (
        scope.select(Conversation)
        .where(
            Conversation.state == ConversationState.ESCALATED,
            Conversation.holder == QUEUE,
        )
        .order_by(Conversation.opened_at)
    )
    return list(scope.session.scalars(statement).all())


def claim(scope: TenantScope, conversation_id: uuid.UUID, *, email: str) -> Conversation:
    conversation = _escalated(scope, conversation_id)
    if conversation.holder not in (QUEUE, email):
        raise AlreadyHeld(f"{conversation_id} is held by {conversation.holder}.")
    _operator(scope, email)
    conversation.holder = email
    scope.session.flush()
    return conversation


def resolve(scope: TenantScope, conversation_id: uuid.UUID) -> Conversation:
    conversation = _escalated(scope, conversation_id)
    conversation.state = ConversationState.CLOSED
    conversation.closed_at = datetime.now(UTC)
    scope.session.flush()
    return conversation


def _escalated(scope: TenantScope, conversation_id: uuid.UUID) -> Conversation:
    conversation = scope.get(Conversation, conversation_id)
    if conversation is None:
        raise LookupError(f"No conversation {conversation_id} for this tenant.")
    if conversation.state is not ConversationState.ESCALATED:
        raise NotEscalated(
            f"{conversation_id} is {conversation.state.value}, not escalated. "
            "Only a thread the agent handed over is a person's to take or to finish."
        )
    return conversation


def _operator(scope: TenantScope, email: str) -> InternalUser:
    matches = scope.all(InternalUser, InternalUser.email == email, InternalUser.active.is_(True))
    if not matches:
        raise UnknownOperator(f"No active operator {email!r} on this tenant's staff.")
    return matches[0]
