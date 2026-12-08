"""The web chat channel. Every message goes through the orchestrator, never straight to an agent."""

from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Protocol

from collection.agents.account import AccountBook
from collection.agents.base import Agent
from collection.agents.conversation import Conversation
from collection.agents.events import Event, EventType
from collection.agents.orchestrator import Orchestrator
from collection.agents.responsive import Responder, ResponsiveAgent
from collection.channels.base import ChannelCapabilities
from collection.channels.delivery import DeliveryLog, DeliveryStatus
from collection.channels.session import Session, SessionStore, clean_message
from collection.rag.index import Retrieved
from collection.voice import audio
from collection.voice.transcribe import Transcriber


class Retriever(Protocol):
    def search(self, query: str, top_k: int = ...) -> list[Retrieved]: ...


HANDOVER_NOTICE = (
    "Vou encaminhar o seu atendimento para uma pessoa da equipe. "
    "Em breve alguém entra em contato por aqui."
)
VOICE_NOTE_PLACEHOLDER = "[mensagem de voz]"
# Disclosing automation is a CDC art. 42 requirement for collection contacts.
GREETING = (
    "Olá! Sou o atendimento automático de cobrança. "
    "Posso ajudar com a sua pendência, parcelamento ou segunda via. "
    "Se precisar, transfiro para uma pessoa da equipe."
)


@dataclass(frozen=True)
class PendingMessage:
    text: str
    delivery_id: str
    invoice_id: str | None = None


class _Mailer(Agent):
    """Delivers scheduled contacts to the mailbox, so `seed` goes through the orchestrator."""

    name = "chat_mailer"
    handles = frozenset({EventType.CONTACT_SCHEDULED})

    def __init__(self, channel: "ChatChannel") -> None:
        self.channel = channel

    def accepts(self, event: Event) -> bool:
        return super().accepts(event) and event.payload.get("channel", "chat") == "chat"

    def handle(self, event: Event) -> list[Event]:
        text = str(event.payload.get("message", "")).strip()
        if not text:
            raise ValueError(f"contact_scheduled {event.event_id} carries no message text")
        delivery_id = self.channel.deliver(event.customer_id, text)
        self.channel._enqueue(
            event.customer_id, PendingMessage(text, delivery_id, event.invoice_id)
        )
        return [event.caused(EventType.CONTACT_SENT, channel="chat", delivery_id=delivery_id)]


@dataclass
class ChatReply:
    session_id: str
    text: str
    intent: str | None = None
    confidence: float = 0.0
    citations: list[str] = field(default_factory=list)
    escalated: bool = False
    escalation_reason: str | None = None
    opted_out: bool = False
    latency_ms: float = 0.0
    responder: str = ""
    events: list[str] = field(default_factory=list)
    transcript: str | None = None
    transcription_confidence: float = 0.0
    needs_confirmation: bool = False
    delivery_id: str | None = None
    sources: list[dict[str, object]] = field(default_factory=list)


SOURCE_CHARS = 700


def cited_passages(passages: list[Retrieved], citations: list[str]) -> list[dict[str, object]]:
    """The retrieved passages the answer cites, as the chat shows them under the reply."""
    cited = set(citations)
    sources: dict[str, dict[str, object]] = {}
    for passage in passages:
        if passage.document_id not in cited or passage.chunk.chunk_id in sources:
            continue
        text = passage.text.strip()
        if len(text) > SOURCE_CHARS:
            text = text[:SOURCE_CHARS].rsplit(" ", 1)[0] + " …"
        sources[passage.chunk.chunk_id] = {
            "document": passage.document_id,
            "passage": passage.chunk.chunk_id,
            "text": text,
            "score": round(float(passage.score), 3),
        }
    return list(sources.values())


class ChatChannel:
    name = "chat"
    capabilities = ChannelCapabilities(
        accepts_audio=True,
        accepts_text=True,
        shows_delivery_status=True,
        realtime=False,
    )
    # The voice call reuses this channel and overrides these two.
    event_channel = "web"
    reply_max_words: int | None = None

    def __init__(
        self,
        retriever: Retriever,
        responder: Responder | None = None,
        store: SessionStore | None = None,
        delivery: DeliveryLog | None = None,
        opted_out: set[str] | None = None,
        transcriber: Transcriber | None = None,
        accounts: AccountBook | None = None,
    ) -> None:
        self.retriever = retriever
        # Not `or`: an empty store is falsy (it has __len__).
        self.store = store if store is not None else SessionStore()
        self.opted_out = opted_out if opted_out is not None else set()
        self.delivery = delivery if delivery is not None else DeliveryLog()
        # Keyed by customer, not session: sessions expire, scheduled contacts must not.
        self._mailbox: dict[str, list[PendingMessage]] = {}
        self._mailbox_lock = Lock()
        self.skipped: list[tuple[str, Event]] = []
        self.audit: list[Event] = []
        self._awaiting_reply: dict[str, list[str]] = {}
        # Shared across sessions: it counts consecutive unclear messages per customer.
        self.agent = ResponsiveAgent(
            index=retriever, responder=responder, transcriber=transcriber, accounts=accounts
        )

    def deliver(self, customer_id: str, text: str, **meta: object) -> str:
        # Owned by the customer until `open()` re-owns it to a session.
        return self.delivery.record(text, owner=customer_id).id

    def seed(self, event: Event) -> str | None:
        """Queue a scheduled contact for the widget; `None` when skipped (see `skipped`)."""
        if not self.store.servable:
            self.skipped.append(("tenant_not_servable", event))
            return None
        orchestrator = Orchestrator(agents=[_Mailer(self)], opted_out=self.opted_out)
        orchestrator.submit(event)
        trace = orchestrator.run()
        # `contact_sent` also lands in `unrouted`; only the submitted event is a wrong-channel skip.
        declined = [e for e in trace.unrouted if e.event_id == event.event_id]
        self.audit.extend(trace.processed + trace.produced + trace.suppressed + declined)
        self.skipped += [("suppressed", e) for e in trace.suppressed]
        self.skipped += [("other_channel", e) for e in declined]
        for produced in trace.produced:
            if produced.type is EventType.CONTACT_SENT:
                return str(produced.payload["delivery_id"])
        return None

    def _enqueue(self, customer_id: str, message: PendingMessage) -> None:
        with self._mailbox_lock:
            self._mailbox.setdefault(customer_id, []).append(message)

    def _drain(self, customer_id: str) -> list[PendingMessage]:
        with self._mailbox_lock:
            waiting = self._mailbox.pop(customer_id, [])
        # Not redundant with the orchestrator: a customer may opt out after the seed.
        if customer_id in self.opted_out:
            return []
        return waiting

    def _purge_opted_out(self) -> None:
        with self._mailbox_lock:
            for customer_id in self.opted_out & self._mailbox.keys():
                del self._mailbox[customer_id]

    def open(self, token: str | None = None) -> tuple[Session, str]:
        session = self.store.open(token)
        session.greeting_delivery_id = self.delivery.record(GREETING, owner=session.session_id).id
        session.record("agent", GREETING, delivery_id=session.greeting_delivery_id)
        self._awaiting_reply[session.session_id] = [session.greeting_delivery_id]
        for pending in self._drain(session.customer_id):
            session.record("agent", pending.text, delivery_id=pending.delivery_id)
            self.delivery.reassign(pending.delivery_id, session.session_id)
            self._awaiting_reply[session.session_id].append(pending.delivery_id)
            if pending.invoice_id:
                session.contact_invoice = pending.invoice_id
        return session, GREETING

    def transcript(self, session_id: str) -> list[dict[str, object]]:
        session = self.store.get(session_id)
        return [
            {
                "role": turn.role,
                "text": turn.text,
                "at": turn.at,
                "intent": turn.intent,
                "delivery_id": turn.delivery_id,
            }
            for turn in session.transcript
        ]

    def send(self, session_id: str, raw: str) -> ChatReply:
        session = self.store.get(session_id)
        session.check_rate()
        text = clean_message(raw)
        history = self._history(session)
        customer_turn = session.record("customer", text)
        self._mark_answered(session)

        orchestrator = Orchestrator(agents=[self.agent], opted_out=self.opted_out)
        orchestrator.submit(
            Event(
                type=EventType.MESSAGE_RECEIVED,
                customer_id=session.customer_id,
                payload={
                    "text": text,
                    "channel": self.event_channel,
                    "session_id": session_id,
                    "contact_invoice": session.contact_invoice,
                    **self._reply_budget(),
                    "history": history,
                },
            )
        )
        trace = orchestrator.run()
        self.opted_out |= orchestrator.opted_out
        self._purge_opted_out()

        reply = self._render(session_id, trace.produced)
        customer_turn.intent = reply.intent
        session.amend(customer_turn)
        self._record_answer(session, reply, trace.produced)
        if reply.escalated:
            session.escalated = True
        self._track_reply(session, reply)
        return reply

    def send_audio(self, session_id: str, path: Path, *, rate_checked: bool = False) -> ChatReply:
        """Route a voice note like `send`; the agent, not the channel, transcribes it."""
        session = self.store.get(session_id)
        if not rate_checked:
            session.check_rate()
        # Rejected here, as a bad request; the agent would turn AudioError into an escalation.
        audio.accept(path)
        history = self._history(session)
        customer_turn = session.record("customer", VOICE_NOTE_PLACEHOLDER)
        self._mark_answered(session)

        orchestrator = Orchestrator(agents=[self.agent], opted_out=self.opted_out)
        orchestrator.submit(
            Event(
                type=EventType.AUDIO_RECEIVED,
                customer_id=session.customer_id,
                payload={
                    "audio_path": str(path),
                    "channel": self.event_channel,
                    "session_id": session_id,
                    "contact_invoice": session.contact_invoice,
                    **self._reply_budget(),
                    "history": history,
                },
            )
        )
        trace = orchestrator.run()
        self.opted_out |= orchestrator.opted_out
        self._purge_opted_out()

        reply = self._render(session_id, trace.produced)
        # An unintelligible clip's transcript is a guess; keep it out of the audit record.
        if reply.transcript and reply.escalation_reason != "audio_unintelligible":
            customer_turn.text = reply.transcript
        customer_turn.intent = reply.intent
        session.amend(customer_turn)
        self._record_answer(session, reply, trace.produced)
        if reply.escalated:
            session.escalated = True
        self._track_reply(session, reply)
        return reply

    def _reply_budget(self) -> dict[str, int]:
        if self.reply_max_words is None:
            return {}
        return {"reply_max_words": self.reply_max_words}

    def _record_answer(self, session: Session, reply: ChatReply, produced: list[Event]) -> None:
        # Responder comes from the payload: an LLM responder may have fallen back to the template.
        answered = next(
            (event.payload for event in produced if event.type is EventType.REPLY_SENT), {}
        )
        session.record(
            "agent",
            reply.text,
            intent=reply.intent,
            escalated=reply.escalated,
            passages=answered.get("passages", []),
            confidence=reply.confidence,
            responder=answered.get("responder", ""),
            latency_ms=reply.latency_ms,
            escalation_reason=reply.escalation_reason,
        )

    def _mark_answered(self, session: Session) -> None:
        for delivery_id in self._awaiting_reply.pop(session.session_id, []):
            self.delivery.advance(delivery_id, DeliveryStatus.RESPONDIDA)

    def _track_reply(self, session: Session, reply: ChatReply) -> None:
        record = self.delivery.record(reply.text, owner=session.session_id)
        reply.delivery_id = record.id
        for turn in reversed(session.transcript):
            if turn.role == "agent":
                turn.delivery_id = record.id
                session.amend(turn)
                break
        if not reply.escalated:
            self._awaiting_reply[session.session_id] = [record.id]

    def _history(self, session: Session) -> Conversation:
        conversation = Conversation()
        for turn in session.transcript:
            if turn.role == "agent" and turn.text == GREETING:
                continue
            conversation.add(turn.role, turn.text, turn.intent)
        return conversation

    def _render(self, session_id: str, produced: list[Event]) -> ChatReply:
        reply = ChatReply(
            session_id=session_id,
            text=HANDOVER_NOTICE,
            events=[event.type.value for event in produced],
        )

        for event in produced:
            if event.type is EventType.OPT_OUT_REQUESTED:
                reply.opted_out = True
                reply.text = (
                    "Pronto, registrei o seu pedido: não enviaremos mais mensagens de "
                    "cobrança por este canal."
                )
                reply.intent = "opt_out"
                if event.payload.get("transcript"):
                    reply.transcript = str(event.payload["transcript"])
                return reply

        for event in produced:
            if event.type is EventType.REPLY_SENT:
                reply.text = str(event.payload.get("text", ""))
                reply.intent = event.payload.get("intent")
                reply.confidence = float(event.payload.get("confidence", 0.0))
                reply.citations = list(event.payload.get("citations", []))
                reply.sources = cited_passages(
                    list(event.payload.get("passages", [])), reply.citations
                )
                reply.latency_ms = float(event.payload.get("latency_ms", 0.0))
                reply.responder = str(event.payload.get("responder", ""))
                transcript = event.payload.get("transcript")
                if transcript is not None:
                    reply.transcript = str(transcript)
                    reply.transcription_confidence = float(
                        event.payload.get("transcription_confidence", 0.0)
                    )
                    reply.needs_confirmation = bool(event.payload.get("needs_confirmation", False))
                return reply

        for event in produced:
            if event.type is EventType.ESCALATED_TO_HUMAN:
                reply.escalated = True
                reply.escalation_reason = event.payload.get("reason")
                reply.intent = event.payload.get("intent")
                reply.confidence = float(event.payload.get("confidence", 0.0))
                transcript = event.payload.get("transcript")
                if transcript:
                    reply.transcript = str(transcript)
                return reply

        reply.escalated = True
        reply.escalation_reason = "unrouted"
        return reply
