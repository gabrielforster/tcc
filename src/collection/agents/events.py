"""Immutable events between the orchestrator and agents; the log is the LGPD audit trail."""

import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum, StrEnum
from typing import Any


class EventType(StrEnum):
    MESSAGE_RECEIVED = "message_received"
    AUDIO_RECEIVED = "audio_received"
    OVERDUE_DETECTED = "overdue_detected"
    RISK_DETECTED = "risk_detected"
    CONTACT_SCHEDULED = "contact_scheduled"
    CONTACT_SENT = "contact_sent"
    REPLY_SENT = "reply_sent"
    ESCALATED_TO_HUMAN = "escalated_to_human"
    OPT_OUT_REQUESTED = "opt_out_requested"
    SUPPRESSED = "suppressed"
    # Recorded by the responsive agent's tools; the reply that carries them is sent alongside.
    AGREEMENT_RECORDED = "agreement_recorded"
    PAYMENT_PROMISED = "payment_promised"
    PAYMENT_REPORTED = "payment_reported"
    SECOND_COPY_REQUESTED = "second_copy_requested"


class Priority(int, Enum):
    """Lower sorts first."""

    RESPONSIVE = 0
    ESCALATION = 1
    PROACTIVE = 2


RESPONSIVE_EVENTS = frozenset(
    {EventType.MESSAGE_RECEIVED, EventType.AUDIO_RECEIVED, EventType.OPT_OUT_REQUESTED}
)


@dataclass(frozen=True)
class Event:
    type: EventType
    customer_id: str
    invoice_id: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    caused_by: str | None = None

    @property
    def priority(self) -> Priority:
        if self.type in RESPONSIVE_EVENTS:
            return Priority.RESPONSIVE
        if self.type == EventType.ESCALATED_TO_HUMAN:
            return Priority.ESCALATION
        return Priority.PROACTIVE

    def caused(self, type: EventType, **payload: Any) -> "Event":
        return Event(
            type=type,
            customer_id=self.customer_id,
            invoice_id=self.invoice_id,
            payload=payload,
            caused_by=self.event_id,
        )

    def with_payload(self, **extra: Any) -> "Event":
        return replace(self, payload={**self.payload, **extra})
