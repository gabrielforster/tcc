"""Routes events to agents; enforces priority and opt-out (CDC art. 42, LGPD) centrally."""

import logging
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field

from collection.agents.base import Agent
from collection.agents.events import Event, EventType
from collection.agents.queue import EventQueue
from collection.telemetry import ESCALATIONS, span

logger = logging.getLogger(__name__)

# Guards against agents triggering each other in a loop.
MAX_CASCADE_DEPTH = 10


@dataclass
class Trace:
    processed: list[Event] = field(default_factory=list)
    produced: list[Event] = field(default_factory=list)
    suppressed: list[Event] = field(default_factory=list)
    unrouted: list[Event] = field(default_factory=list)
    handled_by: dict[str, str] = field(default_factory=dict)

    def counts(self) -> dict[str, int]:
        return {
            "processed": len(self.processed),
            "produced": len(self.produced),
            "suppressed": len(self.suppressed),
            "unrouted": len(self.unrouted),
        }

    def by_type(self) -> dict[str, int]:
        return dict(Counter(event.type.value for event in self.processed))


class Orchestrator:
    def __init__(
        self,
        agents: Iterable[Agent],
        opted_out: set[str] | None = None,
        queue: EventQueue | None = None,
    ) -> None:
        self.agents = list(agents)
        self.queue = queue or EventQueue()
        self.opted_out = opted_out or set()
        self.trace = Trace()

    def route(self, event: Event) -> Agent | None:
        for agent in self.agents:
            if agent.accepts(event):
                return agent
        return None

    def submit(self, event: Event) -> bool:
        return self.queue.push(event)

    def submit_all(self, events: Iterable[Event]) -> int:
        return sum(1 for event in events if self.submit(event))

    def run(self, max_events: int | None = None) -> Trace:
        with span("orchestrator.run") as current:
            self._run(max_events)
            current.set_attributes(self.trace.counts())
        return self.trace

    def _run(self, max_events: int | None) -> None:
        processed = 0
        while (event := self.queue.pop()) is not None:
            if max_events is not None and processed >= max_events:
                self.queue.push(event)
                break

            if self._suppressed(event):
                continue

            agent = self.route(event)
            if agent is None:
                self.trace.unrouted.append(event)
                continue

            self.trace.processed.append(event)
            self.trace.handled_by[event.event_id] = agent.name
            processed += 1

            with span(f"agent.{agent.name}", agent=agent.name, event_type=event.type.value):
                outcome = agent.handle(event)
            for produced in outcome:
                self.trace.produced.append(produced)
                if produced.type == EventType.ESCALATED_TO_HUMAN:
                    reason = str(produced.payload.get("reason"))
                    ESCALATIONS.add(1, {"agent": agent.name, "reason": reason})
                    # No customer data in the log line.
                    logger.info("escalated agent=%s reason=%s", agent.name, reason)
                if self._depth(produced) > MAX_CASCADE_DEPTH:
                    continue
                if produced.type == EventType.OPT_OUT_REQUESTED:
                    self.opted_out.add(produced.customer_id)
                self.queue.push(produced)

    def _suppressed(self, event: Event) -> bool:
        if event.customer_id not in self.opted_out:
            return False
        if event.priority.name == "RESPONSIVE":
            # Opt-out stops outbound collection, not service.
            return False
        self.trace.suppressed.append(event)
        return True

    def _depth(self, event: Event) -> int:
        depth = 0
        seen = {e.event_id: e for e in self.trace.processed + self.trace.produced}
        current = event
        while current.caused_by and current.caused_by in seen and depth <= MAX_CASCADE_DEPTH:
            current = seen[current.caused_by]
            depth += 1
        return depth
