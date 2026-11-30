"""Agent interface: an event in, the events it produced out."""

from abc import ABC, abstractmethod

from collection.agents.events import Event, EventType


class Agent(ABC):
    name: str
    handles: frozenset[EventType] = frozenset()

    def accepts(self, event: Event) -> bool:
        return event.type in self.handles

    @abstractmethod
    def handle(self, event: Event) -> list[Event]: ...


class StubAgent(Agent):
    """Records what it was given and emits a configurable follow-up."""

    def __init__(
        self,
        name: str,
        handles: frozenset[EventType],
        emits: EventType | None = None,
    ) -> None:
        self.name = name
        self.handles = handles
        self.emits = emits
        self.seen: list[Event] = []

    def handle(self, event: Event) -> list[Event]:
        self.seen.append(event)
        if self.emits is None:
            return []
        return [event.caused(self.emits, agent=self.name)]
