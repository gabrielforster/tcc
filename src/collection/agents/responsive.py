"""Responsive agent: classify, escalate, retrieve, compose a grounded answer."""

import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field

from collection.agents.account import AccountBook
from collection.agents.base import Agent
from collection.agents.conversation import (
    CONTEXT_WINDOW,
    Conversation,
    QueryRewriter,
    build_vocabulary,
    get_rewriter,
    resolve_intent,
)
from collection.agents.events import Event, EventType
from collection.agents.intent import Classification, Intent, IntentClassifier
from collection.agents.spoken import select
from collection.agents.tools import Action, Toolbox
from collection.outreach.compose import OPT_OUT_TOKEN
from collection.rag.index import MIN_RELEVANCE, TOP_K, Retrieved, VectorIndex
from collection.telemetry import (
    RESPONDER_DURATION,
    RETRIEVAL_DURATION,
    RETRIEVAL_TOP_SCORE,
    describe_responder,
    span,
    timed,
)
from collection.voice.audio import AudioError
from collection.voice.speak import spoken_words
from collection.voice.transcribe import (
    MIN_CONFIDENCE,
    Transcriber,
    Transcription,
    TranscriptionError,
    needs_confirmation,
)

# Per knowledge/limites-de-alcada.md.
ALWAYS_ESCALATE = frozenset({Intent.DISPUTE})
SMALL_TALK_REPLY = "Olá! Posso ajudar com a sua pendência, um parcelamento ou a segunda via."
# Spoken figures are read back: recognition error on numbers is high (docs/voice.md).
CONFIRM_PREFIX = 'Entendi: "{transcript}". Confirma que é isso?'
UNCLEAR_LIMIT = 3
HANDOVER_TEXT = "Vou encaminhar o seu atendimento para uma pessoa da equipe."


@dataclass
class Answer:
    text: str
    citations: list[str] = field(default_factory=list)
    grounded: bool = True
    responder: str = "template"


class Responder(ABC):
    name: str
    # A tool-using responder is handed the customer's account and decides for itself when
    # a person is needed, so the lexical unclear counter and small-talk reply are skipped.
    uses_tools: bool = False

    def respond_with_tools(
        self,
        message: str,
        intent: Intent,
        passages: list[Retrieved],
        history: Conversation | None,
        toolbox: Toolbox,
        *,
        max_words: int | None = None,
    ) -> Answer:
        return self.respond(message, intent, passages, history, max_words=max_words)

    @abstractmethod
    def respond(
        self,
        message: str,
        intent: Intent,
        passages: list[Retrieved],
        history: Conversation | None = None,
        *,
        max_words: int | None = None,
    ) -> Answer: ...


class TemplateResponder(Responder):
    name = "template"

    OPENERS = {
        Intent.DEBT_INQUIRY: "Sobre a sua pendência:",
        Intent.SECOND_COPY: "Sobre a segunda via:",
        Intent.NEGOTIATION: "Sobre as condições de parcelamento:",
        Intent.PAYMENT_CLAIM: "Sobre o pagamento informado:",
        Intent.DISPUTE: "Sobre a contestação:",
        Intent.OPT_OUT: "Sobre o seu pedido:",
        Intent.UNKNOWN: "Encontrei estas informações:",
    }

    def respond(
        self,
        message: str,
        intent: Intent,
        passages: list[Retrieved],
        history: Conversation | None = None,
        *,
        max_words: int | None = None,
    ) -> Answer:
        if not passages:
            return Answer(
                text=(
                    "Não encontrei essa informação na nossa base. Vou encaminhar para um atendente."
                ),
                citations=[],
                grounded=False,
                responder=self.name,
            )
        opener = self.OPENERS.get(intent, self.OPENERS[Intent.UNKNOWN])
        if max_words is not None:
            return self._spoken(message, opener, passages, max_words)
        body = "\n\n".join(" ".join(p.text.split()) for p in passages[:2])
        citations = list(dict.fromkeys(p.document_id for p in passages[:2]))
        return Answer(
            text=f"{opener}\n\n{body}\n\nFonte: {', '.join(citations)}",
            citations=citations,
            grounded=True,
            responder=self.name,
        )

    def _spoken(
        self, message: str, opener: str, passages: list[Retrieved], max_words: int
    ) -> Answer:
        chosen = select(message, passages, max_words - spoken_words(opener))
        return Answer(
            text=" ".join([opener, *(sentence.text for sentence in chosen)]),
            citations=list(dict.fromkeys(sentence.document_id for sentence in chosen)),
            grounded=True,
            responder=self.name,
        )


@dataclass
class Reply:
    answer: Answer
    classification: Classification
    passages: list[Retrieved]
    escalated: bool
    escalation_reason: str | None
    latency_ms: float
    query: str = ""
    queries: list[str] = field(default_factory=list)
    actions: list[Action] = field(default_factory=list)


class ResponsiveAgent(Agent):
    name = "responsive"
    handles = frozenset({EventType.MESSAGE_RECEIVED, EventType.AUDIO_RECEIVED})

    def __init__(
        self,
        index: VectorIndex,
        classifier: IntentClassifier | None = None,
        responder: Responder | None = None,
        rewriter: QueryRewriter | None = None,
        context_window: int = CONTEXT_WINDOW,
        clock: Callable[[], float] = time.perf_counter,
        transcriber: Transcriber | None = None,
        accounts: AccountBook | None = None,
    ) -> None:
        self.index = index
        self.accounts = accounts
        self.classifier = classifier or IntentClassifier()
        self.responder = responder or TemplateResponder()
        self.rewriter = rewriter or get_rewriter("concat")
        self.context_window = context_window
        self.transcriber = transcriber
        self.clock = clock
        self._unclear: dict[str, int] = {}
        # Per customer, like `_unclear`: a later turn's boleto must follow the agreement.
        self._agreements: dict[str, dict[str, dict]] = {}
        self.vocabulary = build_vocabulary(
            [chunk.text for chunk in getattr(index, "chunks", [])], self.classifier
        )

    def answer(
        self,
        message: str,
        customer_id: str = "anonymous",
        history: Conversation | None = None,
        max_words: int | None = None,
        contact_invoice: str | None = None,
    ) -> Reply:
        started = self.clock()
        classification = resolve_intent(
            self.classifier.classify(message),
            message,
            history,
            self.vocabulary,
            self.context_window,
        )

        if self.responder.uses_tools:
            return self._answer_with_tools(
                message, classification, customer_id, history, started, max_words, contact_invoice
            )

        reason = self._escalation_reason(classification, customer_id)
        if reason is not None:
            return Reply(
                answer=Answer(text=HANDOVER_TEXT, grounded=False),
                classification=classification,
                passages=[],
                escalated=True,
                escalation_reason=reason,
                latency_ms=(self.clock() - started) * 1000,
                query=message,
            )

        if classification.is_confident:
            self._unclear[customer_id] = 0

        if classification.intent is Intent.SMALL_TALK:
            return Reply(
                answer=Answer(text=SMALL_TALK_REPLY, citations=[], grounded=True),
                classification=classification,
                passages=[],
                escalated=False,
                escalation_reason=None,
                latency_ms=(self.clock() - started) * 1000,
                query=message,
            )

        queries = self.rewriter.queries(message, history)
        passages = self._retrieve(queries)
        answer = self._respond(message, classification.intent, passages, history, max_words)

        return Reply(
            answer=answer,
            classification=classification,
            passages=passages,
            escalated=not answer.grounded,
            escalation_reason="no_grounding" if not answer.grounded else None,
            latency_ms=(self.clock() - started) * 1000,
            query=queries[-1],
            queries=queries,
        )

    def _answer_with_tools(
        self,
        message: str,
        classification: Classification,
        customer_id: str,
        history: Conversation | None,
        started: float,
        max_words: int | None,
        contact_invoice: str | None = None,
    ) -> Reply:
        def reply(answer: Answer, reason: str | None, **extra: object) -> Reply:
            return Reply(
                answer=answer,
                classification=classification,
                escalated=reason is not None,
                escalation_reason=reason,
                latency_ms=(self.clock() - started) * 1000,
                **extra,  # type: ignore[arg-type]
            )

        # Policy, not judgement: a dispute goes to a person whatever the model would say.
        if classification.intent in ALWAYS_ESCALATE:
            return reply(
                Answer(text=HANDOVER_TEXT, grounded=False), "dispute", passages=[], query=message
            )
        if classification.intent is Intent.OPT_OUT:
            return reply(Answer(text="", grounded=True), None, passages=[], query=message)

        queries = self.rewriter.queries(message, history)
        passages = self._retrieve(queries)
        account = self.accounts.lookup(customer_id) if self.accounts is not None else None
        toolbox = Toolbox(
            account=account,
            contact_invoice=contact_invoice,
            agreements=self._agreements.setdefault(customer_id, {}),
        )
        answer = self._respond(
            message, classification.intent, passages, history, max_words, toolbox
        )
        escalation = toolbox.escalated()
        reason = None
        if escalation is not None:
            reason = str(escalation.payload["reason"])
        elif not answer.grounded:
            reason = "no_grounding"
        return reply(
            answer,
            reason,
            passages=passages,
            query=queries[-1],
            queries=queries,
            actions=list(toolbox.actions),
        )

    def _respond(
        self,
        message: str,
        intent: Intent,
        passages: list[Retrieved],
        history: Conversation | None,
        max_words: int | None,
        toolbox: Toolbox | None = None,
    ) -> Answer:
        about = describe_responder(self.responder)
        with (
            span("responder", responder=self.responder.name, intent=intent.value, **about) as cur,
            timed(RESPONDER_DURATION, **about) as labels,
        ):
            if toolbox is not None:
                answer = self.responder.respond_with_tools(
                    message, intent, passages, history, toolbox, max_words=max_words
                )
            else:
                answer = self.responder.respond(
                    message, intent, passages, history, max_words=max_words
                )
            labels["responder"] = answer.responder
            labels["grounded"] = answer.grounded
            cur.set_attributes({"answer.responder": answer.responder, "grounded": answer.grounded})
        return answer

    def _retrieve(self, queries: list[str]) -> list[Retrieved]:
        retriever = type(self.index).__name__
        with (
            span("retrieval", retriever=retriever, queries=len(queries)) as current,
            timed(RETRIEVAL_DURATION, retriever=retriever) as labels,
        ):
            passages = self._merge(queries)
            labels["outcome"] = "hit" if passages else "empty"
            current.set_attribute("hits", len(passages))
            if passages:
                top = max(hit.score for hit in passages)
                current.set_attribute("top_score", round(top, 4))
                RETRIEVAL_TOP_SCORE.record(top, {"retriever": retriever})
        return passages

    def _merge(self, queries: list[str]) -> list[Retrieved]:
        # Interleave by rank, not score: longer queries score higher cosines and would
        # crowd out the bare message's hits.
        ranked = [
            [hit for hit in self.index.search(query, top_k=TOP_K) if hit.score >= MIN_RELEVANCE]
            for query in queries
        ]
        merged: dict[str, Retrieved] = {}
        for rank in range(TOP_K):
            for hits in ranked:
                if rank >= len(hits) or len(merged) >= TOP_K:
                    continue
                hit = hits[rank]
                if hit.chunk.chunk_id not in merged:
                    merged[hit.chunk.chunk_id] = hit
        return list(merged.values())

    def _escalation_reason(self, classification: Classification, customer_id: str) -> str | None:
        if classification.intent in ALWAYS_ESCALATE:
            return "dispute"
        if not classification.is_confident:
            self._unclear[customer_id] = self._unclear.get(customer_id, 0) + 1
            if self._unclear[customer_id] >= UNCLEAR_LIMIT:
                return "unclear_repeatedly"
        return None

    def _hear(self, event: Event) -> Transcription:
        if self.transcriber is None:
            raise TranscriptionError("no transcriber is configured; audio cannot be answered")
        path = event.payload.get("audio_path") or event.payload.get("audio")
        if not path:
            raise TranscriptionError("audio_received carried no audio_path")
        return self.transcriber.transcribe_path(str(path))

    def handle(self, event: Event) -> list[Event]:
        heard: Transcription | None = None
        if event.type is EventType.AUDIO_RECEIVED:
            try:
                heard = self._hear(event)
            except (AudioError, TranscriptionError) as error:
                return [
                    event.caused(
                        EventType.ESCALATED_TO_HUMAN,
                        reason="audio_unintelligible",
                        detail=str(error),
                    )
                ]
            if not heard.usable:
                return [
                    event.caused(
                        EventType.ESCALATED_TO_HUMAN,
                        reason="audio_unintelligible",
                        detail=f"confidence {heard.confidence:.2f} below {MIN_CONFIDENCE}",
                        transcript=heard.text,
                        confidence=round(heard.confidence, 3),
                        transcriber=heard.transcriber,
                    )
                ]
            message = heard.text.strip()
        else:
            message = str(event.payload.get("text", "")).strip()
        if not message:
            return [event.caused(EventType.ESCALATED_TO_HUMAN, reason="empty_message")]

        # The read-back comes out of the word budget, not on top of it.
        confirm = heard is not None and needs_confirmation(message)
        read_back = CONFIRM_PREFIX.format(transcript=heard.text) if confirm else ""
        budget = event.payload.get("reply_max_words")
        max_words = max(0, int(budget) - spoken_words(read_back)) if budget else None

        transcript = {"transcript": heard.text} if heard is not None else {}
        # The keyword every outbound contact advertises; matched exactly, never classified.
        if message.strip(" .!").upper() == OPT_OUT_TOKEN:
            return [
                event.caused(EventType.OPT_OUT_REQUESTED, source="responsive_agent", **transcript)
            ]

        history = event.payload.get("history")
        reply = self.answer(
            message,
            customer_id=event.customer_id,
            history=history if isinstance(history, Conversation) else None,
            max_words=max_words,
            contact_invoice=event.payload.get("contact_invoice"),
        )

        opted_out = any(a.type is EventType.OPT_OUT_REQUESTED for a in reply.actions)
        if reply.classification.intent is Intent.OPT_OUT or opted_out:
            return [
                event.caused(EventType.OPT_OUT_REQUESTED, source="responsive_agent", **transcript)
            ]

        # What the customer asked to have done (an agreement, a promise) stands even when
        # the conversation then goes to a person.
        recorded = [
            event.caused(action.type, **action.payload)
            for action in reply.actions
            if action.type not in (EventType.ESCALATED_TO_HUMAN, EventType.OPT_OUT_REQUESTED)
        ]

        if reply.escalated:
            escalation = next(
                (a for a in reply.actions if a.type is EventType.ESCALATED_TO_HUMAN), None
            )
            detail = {"detail": escalation.payload["detail"]} if escalation else {}
            return [
                *recorded,
                event.caused(
                    EventType.ESCALATED_TO_HUMAN,
                    reason=reply.escalation_reason,
                    intent=reply.classification.intent.value,
                    confidence=reply.classification.confidence,
                    **detail,
                    **transcript,
                ),
            ]

        text = reply.answer.text
        spoken: dict[str, object] = {}
        if heard is not None:
            spoken = {
                "transcript": heard.text,
                "transcription_confidence": round(heard.confidence, 3),
                "transcriber": heard.transcriber,
                "needs_confirmation": confirm,
            }
            if confirm:
                text = read_back + " " + text

        return [
            *recorded,
            event.caused(
                EventType.REPLY_SENT,
                text=text,
                intent=reply.classification.intent.value,
                confidence=reply.classification.confidence,
                citations=reply.answer.citations,
                passages=reply.passages,
                responder=reply.answer.responder,
                latency_ms=round(reply.latency_ms, 2),
                **spoken,
            ),
        ]


def get_responder(name: str = "template") -> Responder:
    # Deferred import: collection.llm.responder imports this module.
    if name == "template":
        return TemplateResponder()
    if name == "llm":
        from collection.llm.responder import LLMResponder

        return LLMResponder()
    if name == "agent":
        from collection.llm.responder import ToolResponder

        return ToolResponder()
    raise ValueError(f"Unknown responder: {name!r}. Available: template, llm, agent")
