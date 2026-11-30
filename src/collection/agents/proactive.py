"""Proactive agent: policy gate, channel choice, composition, then a compliance gate.

The compliance check lives here, not in the composer, so composers can be compared.
"""

from collections.abc import Callable
from datetime import UTC, datetime

from collection.agents.base import Agent
from collection.agents.events import Event, EventType
from collection.data.sources.synthetic import delinquency_stage
from collection.outreach.brief import Brief
from collection.outreach.compliance import Compliance, check
from collection.outreach.compose import Composer, TemplateComposer
from collection.rules.policy import ContactHistory, ContactPolicy
from collection.telemetry import COMPLIANCE_CHECKS, COMPLIANCE_VIOLATIONS

CHANNEL_BY_STAGE = {
    "pre_due": "chat",
    "1-7": "chat",
    "8-30": "chat",
    "31-60": "voice",
    "60+": "voice",
}

HistoryLookup = Callable[[str, str | None], ContactHistory]


def _no_history(customer_id: str, invoice_id: str | None) -> ContactHistory:
    return ContactHistory()


def _measure(compliance: Compliance, composer: str, channel: str) -> None:
    # Label by violation kind only; the full violation can name the customer's amount.
    labels = {"composer": composer, "channel": channel}
    outcome = "sendable" if compliance.sendable else "blocked"
    COMPLIANCE_CHECKS.add(1, {**labels, "outcome": outcome})
    for violation in compliance.violations:
        COMPLIANCE_VIOLATIONS.add(1, {**labels, "kind": violation.split(":", 1)[0]})


class ProactiveAgent(Agent):
    name = "proactive"
    handles = frozenset({EventType.OVERDUE_DETECTED, EventType.RISK_DETECTED})

    def __init__(
        self,
        policy: ContactPolicy | None = None,
        history: HistoryLookup = _no_history,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        composer: Composer | None = None,
    ) -> None:
        self.policy = policy or ContactPolicy()
        self.history = history
        self.clock = clock
        self.composer = composer or TemplateComposer()

    def handle(self, event: Event) -> list[Event]:
        now = self.clock()
        history = self.history(event.customer_id, event.invoice_id)
        decision = self.policy.evaluate(history, moment=now)

        if not decision.allowed:
            return [
                event.caused(
                    EventType.SUPPRESSED,
                    reason=decision.reason.value if decision.reason else "unknown",
                    detail=decision.detail,
                    retry_at=decision.retry_at.isoformat() if decision.retry_at else None,
                )
            ]

        days_late = int(event.payload.get("days_late", 0))
        stage = delinquency_stage(days_late)
        channel = CHANNEL_BY_STAGE.get(stage, "chat")
        attempt = history.attempts + 1
        amount = float(event.payload.get("amount", 0.0))

        brief = Brief(
            customer_id=event.customer_id,
            invoice_id=event.invoice_id,
            amount=amount,
            days_late=days_late,
            customer_name=str(event.payload.get("customer_name", "")),
            attempt=attempt,
            channel=channel,
        )
        message = self.composer.compose(brief)
        compliance = check(message, brief)
        _measure(compliance, composer=message.composer, channel=channel)

        if not compliance.sendable:
            return [
                event.caused(
                    EventType.ESCALATED_TO_HUMAN,
                    reason="message_not_compliant",
                    detail="; ".join(compliance.violations),
                    composer=message.composer,
                    delinquency_stage=stage,
                    channel=channel,
                )
            ]

        return [
            event.caused(
                EventType.CONTACT_SCHEDULED,
                channel=channel,
                delinquency_stage=stage,
                attempt_number=attempt,
                scheduled_for=now.isoformat(),
                message=message.text,
                composer=message.composer,
                message_chars=compliance.length,
                expected_value=round(
                    self.policy.expected_value(attempt, channel, amount),
                    2,
                ),
            )
        ]
