"""The contract every channel implements. Agents must not import channels."""

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

DELIVERY_CHANNELS: frozenset[str] = frozenset({"chat", "voice", "sms", "email"})


@dataclass(frozen=True)
class ChannelCapabilities:
    accepts_audio: bool
    accepts_text: bool
    shows_delivery_status: bool
    realtime: bool
    # Word budget for spoken replies; None where replies are read.
    max_reply_words: int | None = None


@runtime_checkable
class Channel(Protocol):
    name: str
    capabilities: ChannelCapabilities

    def deliver(self, customer_id: str, text: str, **meta: object) -> str:
        """Send `text` to the customer and return a delivery id to track it by."""
        ...
