"""HTTP surface for the web chat channel.

Thin by design: it validates, maps channel errors onto status codes, and serves the widget.
Everything else belongs to `collection.channels.web`, which in turn delegates to the
orchestrator. If this file starts making decisions about what to say, the channel boundary
has been lost.

The status codes are chosen for a widget running on someone else's page, where the only
thing distinguishing "try again in a moment" from "start over" is the number it gets back:

* `401` the token did not verify -- the host application must mint a new one;
* `403` the tenant exists and is not serving conversations yet (spec 6.2) -- retrying
  changes nothing, and nothing the customer does will;
* `404` the session is unknown or expired -- open a new one and keep the transcript; also
  an embed naming a tenant that does not exist, which is a wrong address, not a refusal;
* `409` the thread hit its turn cap and a person has it -- stop sending;
* `422` the message was empty or too long -- the widget can say so without a round trip;
  also a voice note the decoder refused (not audio, too short, too long);
* `429` rate limited -- back off, do not reopen the session.

A channel is built once, per tenant, and kept. Without a `default_tenant_key` there is one
channel on the in-memory store and the same `VectorIndex` the CLI uses, so the answers
served here are the answers the evaluation measured; with one, the channel reads and
writes that tenant's rows and the conversation outlives the process.
"""

import os
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock

from fastapi import APIRouter, HTTPException, UploadFile
from fastapi.responses import FileResponse, RedirectResponse

from collection.agents.responsive import Responder, get_responder
from collection.api.schemas import (
    AudioMessageResponse,
    DeliveryReport,
    DeliveryResponse,
    MessageRequest,
    MessageResponse,
    SessionRequest,
    SessionResponse,
    TranscriptResponse,
    TranscriptTurn,
)
from collection.channels.delivery import (
    BackwardsStatus,
    ConversationDeliveries,
    DatabaseDeliveryLog,
    DeliveryStatus,
)
from collection.channels.session import (
    ConversationEnded,
    DatabaseSessionStore,
    InvalidMessage,
    RateLimited,
    SessionNotFound,
    TenantNotServable,
    TokenError,
    UnknownTenant,
    resolve_tenant,
    tenant_key_for_slug,
)
from collection.channels.web import ChatChannel
from collection.config import settings
from collection.db.repository import TenantScope
from collection.db.session import session_factory
from collection.rag.documents import load_customer_facing
from collection.rag.index import VectorIndex
from collection.rag.retriever import PgVectorRetriever
from collection.voice.audio import AudioError
from collection.voice.transcribe import Transcriber, WhisperTranscriber

WEB_DIR = Path(__file__).resolve().parents[1] / "web"

_STATUS = {
    TokenError: 401,
    # The embed names a tenant that does not exist. Not 401: the key identifies and never
    # authorises, so being wrong about it is a wrong address, not a failed login.
    UnknownTenant: 404,
    SessionNotFound: 404,
    ConversationEnded: 409,
    # The tenant exists and is not serving conversations yet (spec 6.2). Nothing the
    # caller can fix by retrying or by opening a new session, so it is not a 404.
    TenantNotServable: 403,
    InvalidMessage: 422,
    RateLimited: 429,
    # A clip the decoder refused is a request the caller can fix, like an empty message.
    # `TranscriptionError` is deliberately absent: the agent turns it into an escalation,
    # so it never reaches this layer.
    AudioError: 422,
}

#: Upload ceiling. A two-minute OPUS note is well under a megabyte; this only stops a
#: caller streaming something enormous into a temp file before the length check runs.
MAX_UPLOAD_BYTES = 16 * 1024 * 1024
UPLOAD_CHUNK_BYTES = 64 * 1024


def _read_capped(file: UploadFile) -> bytes:
    """Read the upload in chunks, refusing with 413 as soon as it passes the ceiling."""
    chunks: list[bytes] = []
    total = 0
    while chunk := file.file.read(UPLOAD_CHUNK_BYTES):
        total += len(chunk)
        if total > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413, detail=f"upload is larger than {MAX_UPLOAD_BYTES} bytes"
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _http_error(error: Exception) -> HTTPException:
    for kind, status in _STATUS.items():
        if isinstance(error, kind):
            return HTTPException(status_code=status, detail=str(error))
    return HTTPException(status_code=400, detail=str(error))


def default_responder() -> Responder:
    """The LLM when a key is configured, the template otherwise.

    The templated answer quotes whole passages, which is correct and unreadable in a chat
    bubble -- a customer asking about interest gets the entire FAQ. So generation is the
    right default *when it is available*, and falling back rather than failing is what
    keeps a fresh clone, CI and the demo page working with no key at all.
    """
    if llm_configured():
        return get_responder("llm")
    return get_responder("template")


_transcriber: Transcriber | None = None
_transcriber_lock = Lock()


def default_transcriber() -> Transcriber:
    """The recogniser for the widget's voice notes: the call server's Whisper, one per process.

    Shared across tenants because the model is the expensive part and holds no tenant
    state. Built here but loaded on the first voice note, so a server that only ever sees
    text never pays for it. Without a transcriber the agent escalates every voice note
    as unintelligible, which is what the widget's mic button did before this existed.
    """
    global _transcriber
    with _transcriber_lock:
        if _transcriber is None:
            _transcriber = WhisperTranscriber()
        return _transcriber


def llm_configured() -> bool:
    """Whether the configured provider can answer: a key for Anthropic, a chosen endpoint for
    an OpenAI-compatible one.

    `LLM_PROVIDER=openai` is an explicit choice (a hosted API or an Ollama box); the default
    `anthropic` is not, so it needs its key before the chat leans on it.
    """
    if settings.llm_provider == "openai":
        return True
    return bool(settings.anthropic_api_key or os.environ.get("ANTHROPIC_API_KEY"))


class ChatService:
    """Holds a channel per tenant, so retrieval is wired once rather than per request.

    A channel is the expensive thing here -- an index or a retriever, a classifier and an
    agent that counts unclear messages across a customer's whole thread -- so it is built
    once and kept. With no `default_tenant_key` there is no database behind the chat at
    all: one channel on the in-memory store, which is the fresh clone, the demo page and
    the test suite.

    Only `/sessions` carries a tenant key, so which tenant a later request belongs to is
    remembered here, by session id. That map is in this process and nowhere else: a
    restart keeps the conversations (they are rows) and loses the routing, so a widget
    that outlives the server is answered 404 and opens a new session. Making that durable
    means resolving the tenant from the session id, which is §6.8's work, not this one's.
    """

    def __init__(self, channel: ChatChannel | None = None) -> None:
        self._channel = channel
        self._tenants: dict[str, ChatChannel] = {}
        self._sessions: dict[str, ChatChannel] = {}
        self._lock = Lock()
        self._default_key: str | None = None

    @property
    def default_key(self) -> str:
        """The default tenant's key: `default_tenant_key`, else the one `default_tenant_slug`
        names, else empty (the in-memory channel). Resolved once, on first use."""
        if self._default_key is None:
            key = settings.default_tenant_key.strip()
            slug = settings.default_tenant_slug.strip()
            self._default_key = key or (tenant_key_for_slug(slug) if slug else "")
        return self._default_key

    def load(self) -> None:
        if self._channel is None:
            self._channel = self._build(self.default_key)

    @property
    def channel(self) -> ChatChannel:
        """The channel for a request that names no tenant."""
        if self._channel is None:
            raise HTTPException(
                status_code=503, detail="Chat is still starting. Try again in a moment."
            )
        return self._channel

    def channel_for(self, tenant_key: str | None) -> ChatChannel:
        """The channel serving a tenant, built on first use."""
        key = (tenant_key or self.default_key).strip()
        if not key or key == self.default_key:
            return self.channel
        with self._lock:
            if key not in self._tenants:
                self._tenants[key] = self._build(key)
            return self._tenants[key]

    def of_session(self, session_id: str) -> ChatChannel:
        """The channel a session was opened on; the default one for anything else."""
        with self._lock:
            return self._sessions.get(session_id, self.channel)

    def remember(self, session_id: str, channel: ChatChannel) -> None:
        with self._lock:
            self._sessions[session_id] = channel

    def forget(self, session_id: str) -> None:
        """Drop the routing for a session the caller has closed."""
        with self._lock:
            self._sessions.pop(session_id, None)

    def _build(self, tenant_key: str) -> ChatChannel:
        """The channel for a tenant key, or the in-memory one when there is no key.

        Everything durable hangs off one `TenantScope`: the retriever reads that tenant's
        knowledge, the store writes its conversations and turns, the delivery log its
        deliveries. One scope, so one tenant, decided here and not restated anywhere
        downstream.
        """
        if not tenant_key.strip():
            # Customer-facing only, as the pgvector path is: this index has no audience.
            index = VectorIndex()
            index.add_documents(load_customer_facing(settings.dir_knowledge)).build()
            return ChatChannel(
                retriever=index, responder=default_responder(), transcriber=default_transcriber()
            )

        tenant = resolve_tenant(tenant_key.strip())
        scope = TenantScope(session_factory()(), tenant.id)
        store = DatabaseSessionStore(scope)
        return ChatChannel(
            retriever=PgVectorRetriever(scope),
            responder=default_responder(),
            transcriber=default_transcriber(),
            store=store,
            delivery=ConversationDeliveries(DatabaseDeliveryLog(scope), store),
        )


@asynccontextmanager
async def chat_lifespan(service: ChatService) -> AsyncIterator[None]:
    service.load()
    yield


def create_router(service: ChatService) -> APIRouter:
    router = APIRouter(prefix="/chat", tags=["chat"])

    @router.post("/sessions", response_model=SessionResponse, status_code=201)
    def open_session(request: SessionRequest) -> SessionResponse:
        """Open a conversation on the tenant the embed names, or on the default one."""
        try:
            channel = service.channel_for(request.tenant_key)
            session, greeting = channel.open(request.token)
        except Exception as error:
            raise _http_error(error) from error
        service.remember(session.session_id, channel)
        return SessionResponse(
            session_id=session.session_id,
            greeting=greeting,
            identified=session.identified,
            delivery_id=session.greeting_delivery_id,
        )

    @router.post("/sessions/{session_id}/messages", response_model=MessageResponse)
    def send_message(session_id: str, request: MessageRequest) -> MessageResponse:
        try:
            reply = service.of_session(session_id).send(session_id, request.text)
        except Exception as error:
            raise _http_error(error) from error
        return MessageResponse(**vars(reply))

    @router.post("/sessions/{session_id}/audio", response_model=AudioMessageResponse)
    def send_audio(session_id: str, file: UploadFile) -> AudioMessageResponse:
        """Accept a voice note.

        The client's file name is kept, directories stripped: `audio.accept` judges the
        container by its suffix, and the scripted recogniser keys its transcripts on the stem.
        """
        name = Path(file.filename or "").name or "upload"
        channel = service.of_session(session_id)
        try:
            # Resolve the session and spend a rate-limit hit *before* touching the body.
            # Session creation needs no auth, so anything read first is reachable by a
            # caller who invented the id and is not yet limited.
            session = channel.store.get(session_id)
            session.check_rate()
            data = _read_capped(file)
            with tempfile.TemporaryDirectory(prefix="voice-") as directory:
                path = Path(directory) / name
                path.write_bytes(data)
                reply = channel.send_audio(session_id, path, rate_checked=True)
        # Only the errors this layer knows how to explain. Anything else -- an OSError
        # writing the temp file, a bug in rendering -- is ours, not the caller's, and
        # should surface as a 500 rather than a tidy 400.
        except tuple(_STATUS) as error:
            raise _http_error(error) from error
        return AudioMessageResponse(**vars(reply))

    @router.post("/sessions/{session_id}/deliveries/{delivery_id}", response_model=DeliveryResponse)
    def report_delivery(
        session_id: str, delivery_id: str, report: DeliveryReport
    ) -> DeliveryResponse:
        """The widget reporting that it rendered (`entregue`) or showed (`lida`) a message.

        Client-reported, so it is a claim and not a receipt; see `channels.delivery`.

        A report that lands after the customer already replied finds the record at
        `respondida`. That is an ordinary race (the reply and the report travel
        independently), so it answers 200 with `applied: false` and the status on record.
        Any other step backwards, such as `entregue` after `lida`, contradicts the record and
        is a 409. An unknown delivery id, or one that belongs to another session, is a 404.
        """
        channel = service.of_session(session_id)
        try:
            channel.store.get(session_id)
        except Exception as error:
            raise _http_error(error) from error
        status = DeliveryStatus(report.status)
        try:
            owner = channel.delivery.of(delivery_id).owner
            # Another session's message is reported as absent, not forbidden: the caller
            # learns nothing about ids that are not theirs. `None` is unowned and allowed.
            if owner is not None and owner != session_id:
                raise KeyError(delivery_id)
            record = channel.delivery.advance(delivery_id, status)
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown delivery id") from None
        except BackwardsStatus as late:
            if late.current is DeliveryStatus.RESPONDIDA:
                return DeliveryResponse(
                    delivery_id=delivery_id, status=late.current.value, applied=False
                )
            raise HTTPException(status_code=409, detail=str(late)) from late
        return DeliveryResponse(delivery_id=delivery_id, status=record.status.value, applied=True)

    @router.get("/sessions/{session_id}", response_model=TranscriptResponse)
    def transcript(session_id: str) -> TranscriptResponse:
        try:
            session = service.of_session(session_id).store.get(session_id)
        except Exception as error:
            raise _http_error(error) from error
        return TranscriptResponse(
            session_id=session.session_id,
            identified=session.identified,
            escalated=session.escalated,
            turns=[
                TranscriptTurn(
                    role=turn.role,
                    text=turn.text,
                    at=turn.at,
                    intent=turn.intent,
                    delivery_id=turn.delivery_id,
                )
                for turn in session.transcript
            ],
        )

    @router.delete("/sessions/{session_id}", status_code=204)
    def close_session(session_id: str) -> None:
        service.of_session(session_id).store.close(session_id)
        service.forget(session_id)

    @router.get("/widget.js", include_in_schema=False)
    def widget() -> FileResponse:
        return FileResponse(
            WEB_DIR / "widget.js",
            media_type="application/javascript",
            headers={"Cache-Control": "public, max-age=300"},
        )

    @router.get("/demo", include_in_schema=False)
    def demo() -> RedirectResponse:
        """The page moved to `/app/chat`; old links and the poster's draft still point here."""
        return RedirectResponse("/app/chat", status_code=301)

    return router
