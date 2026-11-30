"""Runs the proactive agent over a fixture of overdue receivables and seeds the chat channel."""

from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from collection.agents.events import Event, EventType
from collection.agents.orchestrator import Orchestrator
from collection.agents.proactive import ProactiveAgent
from collection.channels.web import ChatChannel
from collection.config import settings
from collection.rag.documents import load_customer_facing
from collection.rag.index import VectorIndex

# A weekday inside business hours, so the rules engine's time window never blocks the demo.
DEMO_CLOCK = datetime(2026, 9, 10, 10, 30, tzinfo=ZoneInfo("America/Sao_Paulo"))

SEED_DEMO_CUSTOMER = "cus_a"

OPTED_OUT = frozenset({"cus_optout"})


def overdue() -> list[Event]:
    return [
        Event(
            type=EventType.OVERDUE_DETECTED,
            customer_id=SEED_DEMO_CUSTOMER,
            invoice_id="inv_1",
            payload={"days_late": 12, "amount": 1250.0, "customer_name": "Marina"},
        ),
        Event(
            type=EventType.OVERDUE_DETECTED,
            customer_id="cus_b",
            invoice_id="inv_2",
            payload={"days_late": 3, "amount": 420.5, "customer_name": "Joaquim"},
        ),
        Event(
            type=EventType.OVERDUE_DETECTED,
            customer_id="cus_c",
            invoice_id="inv_3",
            payload={"days_late": 45, "amount": 3400.0, "customer_name": "Alice"},
        ),
        Event(
            type=EventType.OVERDUE_DETECTED,
            customer_id="cus_optout",
            invoice_id="inv_4",
            payload={"days_late": 20, "amount": 800.0, "customer_name": "Rui"},
        ),
    ]


@dataclass(frozen=True)
class SeedResult:
    seeded: list[tuple[Event, str]] = field(default_factory=list)
    suppressed: list[Event] = field(default_factory=list)
    other_channel: list[Event] = field(default_factory=list)
    escalated: list[Event] = field(default_factory=list)

    @property
    def total(self) -> int:
        return (
            len(self.seeded) + len(self.suppressed) + len(self.other_channel) + len(self.escalated)
        )


def run(channel: ChatChannel | None = None, events: list[Event] | None = None) -> SeedResult:
    if channel is None:
        index = VectorIndex().add_documents(load_customer_facing(settings.dir_knowledge)).build()
        channel = ChatChannel(retriever=index)

    channel.opted_out |= set(OPTED_OUT)

    agent = ProactiveAgent(clock=lambda: DEMO_CLOCK)
    orchestrator = Orchestrator(agents=[agent], opted_out=channel.opted_out)
    orchestrator.submit_all(events if events is not None else overdue())
    trace = orchestrator.run()

    result = SeedResult(suppressed=list(trace.suppressed))
    before = len(channel.skipped)
    for produced in trace.produced:
        if produced.type is EventType.ESCALATED_TO_HUMAN:
            result.escalated.append(produced)
        elif produced.type is EventType.SUPPRESSED:
            result.suppressed.append(produced)
        elif produced.type is EventType.CONTACT_SCHEDULED:
            delivery_id = channel.seed(produced)
            if delivery_id is not None:
                result.seeded.append((produced, delivery_id))

    for reason, event in channel.skipped[before:]:
        if reason == "other_channel":
            result.other_channel.append(event)
        else:
            result.suppressed.append(event)
    return result


def summary_lines(result: SeedResult) -> list[str]:
    lines = [
        f"seed: {len(result.seeded)} seeded, {len(result.suppressed)} suppressed, "
        f"{len(result.other_channel)} for another channel, {len(result.escalated)} escalated "
        f"({result.total} receivables considered)"
    ]
    lines += [f"seed:   {event.customer_id} -> waiting ({dlv})" for event, dlv in result.seeded]
    lines.append(
        "seed: seeded, not pushed -- each message waits in the customer's mailbox until "
        "the widget is opened."
    )
    return lines
