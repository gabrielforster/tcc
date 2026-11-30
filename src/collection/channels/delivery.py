"""Monotonic outbound status. ENTREGUE and LIDA are client-reported, not carrier receipts."""

import secrets
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Lock
from typing import TYPE_CHECKING

from collection.domain.delivery import DeliveryStatus

if TYPE_CHECKING:
    from collection.channels.session import DatabaseSessionStore
    from collection.db.models.conversation import Conversation, Turn
    from collection.db.models.delivery import Delivery
    from collection.db.repository import TenantScope


class BackwardsStatus(ValueError):
    def __init__(self, delivery_id: str, current: "DeliveryStatus", attempted: "DeliveryStatus"):
        super().__init__(
            f"{delivery_id} is already {current.value}; it cannot go back to {attempted.value}"
        )
        self.delivery_id = delivery_id
        self.current = current
        self.attempted = attempted


_RANK = {status: rank for rank, status in enumerate(DeliveryStatus)}


@dataclass(frozen=True)
class DeliveryRecord:
    id: str
    status: DeliveryStatus
    at: float
    owner: str | None = None


class DeliveryLog:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._records: dict[str, DeliveryRecord] = {}
        self._lock = Lock()

    def record(self, text: str, owner: str | None = None) -> DeliveryRecord:
        record = DeliveryRecord(
            id=f"dlv_{secrets.token_hex(8)}",
            status=DeliveryStatus.ENVIADA,
            at=self._clock(),
            owner=owner,
        )
        with self._lock:
            self._records[record.id] = record
        return record

    def advance(self, delivery_id: str, status: DeliveryStatus) -> DeliveryRecord:
        with self._lock:
            current = self._records[delivery_id]
            if _RANK[status] < _RANK[current.status]:
                raise BackwardsStatus(delivery_id, current.status, status)
            if status is current.status:
                return current
            updated = DeliveryRecord(
                id=delivery_id, status=status, at=self._clock(), owner=current.owner
            )
            self._records[delivery_id] = updated
            return updated

    def reassign(self, delivery_id: str, owner: str | None) -> DeliveryRecord:
        with self._lock:
            current = self._records[delivery_id]
            updated = DeliveryRecord(
                id=delivery_id, status=current.status, at=current.at, owner=owner
            )
            self._records[delivery_id] = updated
            return updated

    def of(self, delivery_id: str) -> DeliveryRecord:
        with self._lock:
            return self._records[delivery_id]


_STAMP = {
    DeliveryStatus.ENVIADA: "sent_at",
    DeliveryStatus.ENTREGUE: "delivered_at",
    DeliveryStatus.LIDA: "read_at",
    DeliveryStatus.RESPONDIDA: "replied_at",
}


class DatabaseDeliveryLog:
    def __init__(self, scope: "TenantScope", clock: Callable[[], float] = time.time) -> None:
        self._scope = scope
        self._clock = clock

    def record(
        self,
        text: str,
        owner: str | None = None,
        *,
        conversation: "Conversation",
        turn: "Turn | None" = None,
    ) -> DeliveryRecord:
        from collection.db.models.delivery import Delivery

        row = Delivery(
            conversation_id=conversation.id,
            turn_id=turn.id if turn is not None else None,
            status=DeliveryStatus.ENVIADA,
            owner=owner,
            sent_at=self._now(),
        )
        self._scope.add(row)
        self._scope.session.flush()
        return self._record(row)

    def advance(self, delivery_id: str, status: DeliveryStatus) -> DeliveryRecord:
        row = self._lock(delivery_id)
        if _RANK[status] < _RANK[row.status]:
            raise BackwardsStatus(delivery_id, row.status, status)
        if status is row.status:
            return self._record(row)
        row.status = status
        setattr(row, _STAMP[status], self._now())
        self._scope.session.flush()
        return self._record(row)

    def get(self, delivery_id: str) -> DeliveryRecord:
        return self._record(self._find(delivery_id))

    def reassign(
        self, delivery_id: str, owner: str | None, *, conversation: "Conversation | None" = None
    ) -> DeliveryRecord:
        row = self._find(delivery_id)
        vacated = row.conversation_id
        row.owner = owner
        if conversation is not None:
            row.conversation_id = conversation.id
        self._scope.session.flush()
        if conversation is not None and vacated != conversation.id:
            self._close_if_empty(vacated)
        return self._record(row)

    def _close_if_empty(self, conversation_id: uuid.UUID) -> None:
        from collection.db.models.conversation import Conversation, ConversationState
        from collection.db.models.conversation import Turn as TurnRow
        from collection.db.models.delivery import Delivery

        conversation = self._scope.get(Conversation, conversation_id)
        if conversation is None or conversation.state is not ConversationState.OPEN:
            return
        if self._scope.all(TurnRow, TurnRow.conversation_id == conversation_id):
            return
        if self._scope.all(Delivery, Delivery.conversation_id == conversation_id):
            return
        conversation.state = ConversationState.CLOSED
        conversation.closed_at = datetime.now(UTC)
        self._scope.session.flush()

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self._clock(), UTC)

    def _find(self, delivery_id: str, *, lock: bool = False) -> "Delivery":
        from collection.db.models.delivery import Delivery

        try:
            key = uuid.UUID(delivery_id)
        except ValueError:
            raise KeyError(delivery_id) from None
        query = self._scope.select(Delivery).where(Delivery.id == key)
        # populate_existing: a waiter blocked on the lock must see the winner's commit.
        query = query.with_for_update().execution_options(populate_existing=True) if lock else query
        row = self._scope.session.scalars(query).first()
        if row is None:
            raise KeyError(delivery_id)
        return row

    def _lock(self, delivery_id: str) -> "Delivery":
        return self._find(delivery_id, lock=True)

    @staticmethod
    def _record(row: "Delivery") -> DeliveryRecord:
        stamp = getattr(row, _STAMP[row.status])
        return DeliveryRecord(
            id=str(row.id), status=row.status, at=stamp.timestamp(), owner=row.owner
        )


class ConversationDeliveries:
    """`DeliveryLog`'s interface over `DatabaseDeliveryLog`, resolving owners to conversations."""

    def __init__(self, log: DatabaseDeliveryLog, store: "DatabaseSessionStore") -> None:
        self._log = log
        self._store = store

    def record(self, text: str, owner: str | None = None) -> DeliveryRecord:
        if not owner:
            raise ValueError("a recorded delivery needs an owner: a row belongs to a conversation")
        with self._store.unit():
            return self._log.record(
                text, owner=owner, conversation=self._store.conversation_of(owner)
            )

    def advance(self, delivery_id: str, status: DeliveryStatus) -> DeliveryRecord:
        with self._store.unit():
            return self._log.advance(delivery_id, status)

    def reassign(self, delivery_id: str, owner: str | None) -> DeliveryRecord:
        with self._store.unit():
            conversation = self._store.conversation_of(owner) if owner else None
            return self._log.reassign(delivery_id, owner, conversation=conversation)

    def of(self, delivery_id: str) -> DeliveryRecord:
        with self._store.unit():
            return self._log.get(delivery_id)
